from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import http.client
import importlib.metadata as metadata
import io
import json
import os
import queue
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple, Optional
from urllib.parse import urlparse
from urllib.request import Request, url2pathname, urlopen

from . import (agents, codex_watch, crypto, inbox, instructions, ios, permissions, relay, repo_inbox, review, site,
               summary, watch)
from . import artifact, ci, hosted, rows
from . import run as headless
from .permissions import allow_commands
from .summary import WORKFLOW_PATH
from .config import (
    CONFIG_NAME,
    DESTINATIONS,
    PRIORITY,
    SECRETS,
    SETTINGS,
    Change,
    ConfigError,
    Config,
    allow,
    allowed_path,
    approvals,
    disallow,
    is_destination,
    is_s3,
    parse_value,
    peers as configured_peers,
    redact,
    same_value,
    unset_value,
    user_config_path,
    write_value,
)
from .config import load as load_config
from .core import (
    DISTRIBUTION,
    PRIORITIES,
    STATUSES,
    EnvironmentError,
    FileAction,
    InitError,
    Issue,
    ProjectorError,
    ProjectStore,
    UsageError,
    discover_git_root,
    distribution_version,
    grouped_projects,
    interruptible_waits,
    json_scalar,
    json_text,
    state_home,
)


UPSTREAM = "ninjudd/projector"
INSTALLER_URL = "https://projector.bot/install.sh"


def install_record() -> dict:
    """Where pip recorded this command's install came from, as `direct_url.json` holds it."""

    try:
        distribution = metadata.distribution(DISTRIBUTION)
    except metadata.PackageNotFoundError as error:
        raise EnvironmentError(
            "cannot upgrade: project is not an installed distribution"
        ) from error
    text = distribution.read_text("direct_url.json")
    if text is None:
        raise EnvironmentError(
            "cannot upgrade: the installed command does not record where it came from"
        )
    return json.loads(text)


def checkout(record: dict) -> Optional[Path]:
    """The checkout this command was installed from, or None for any other install.

    pip records the source of every install in `direct_url.json`, so the
    command can find its own installer without being told where the checkout
    is. A command installed from a release archive or a Git URL has none.
    """

    if "dir_info" not in record:
        return None
    path = Path(url2pathname(urlparse(record["url"]).path))
    if not path.is_dir():
        raise EnvironmentError(f"cannot upgrade: install source no longer exists: {path}")
    return path


def github_repository(url: str) -> Optional[str]:
    """owner/repo of a GitHub archive or Git URL, the two ways a release installs."""

    match = re.match(r"(?:git\+)?https://github\.com/([^/]+)/([^/@#]+?)(?:\.git)?(?:[/@#]|$)", url)
    return f"{match.group(1)}/{match.group(2)}" if match else None


RELEASE_LOOKUP_TIMEOUT = 15
GITHUB_API = "https://api.github.com"


def release_tag(repository: str) -> tuple[Optional[str], str]:
    """The tag of `repository`'s newest GitHub release, or None and the reason it could not be read.

    `gh` answers when it is signed in, which also spares the anonymous API's
    rate limit. Without it, or when it fails, the anonymous API answers.
    """

    reasons = []
    gh = shutil.which(os.environ.get("PROJECTOR_GH_COMMAND", "gh"))
    if gh is not None:
        try:
            result = subprocess.run(
                [gh, "api", "--hostname", "github.com", f"repos/{repository}/releases/latest", "--jq", ".tag_name"],
                capture_output=True, text=True, timeout=RELEASE_LOOKUP_TIMEOUT, check=False,
            )
            if result.returncode == 0 and plain_ref(result.stdout.strip()):
                return result.stdout.strip(), ""
            said = result.stderr.strip().splitlines()
            reasons.append(f"gh: {said[-1] if said else f'exit {result.returncode}'}")
        except (OSError, subprocess.SubprocessError) as error:
            reasons.append(f"gh: {error}")
    request = Request(f"{GITHUB_API}/repos/{repository}/releases/latest",
                      headers={"Accept": "application/vnd.github+json", "User-Agent": "projector-cli"})
    try:
        with urlopen(request, timeout=RELEASE_LOOKUP_TIMEOUT) as response:
            release = json.loads(response.read())
    except (OSError, ValueError, http.client.HTTPException) as error:
        reasons.append(f"GitHub API: {error}")
    else:
        tag = release.get("tag_name") if isinstance(release, dict) else None
        if isinstance(tag, str) and plain_ref(tag):
            return tag, ""
        reasons.append("GitHub API: the newest release names no tag")
    return None, "; ".join(reasons)


def plain_ref(ref: str) -> bool:
    """Whether `ref` is a tag name that fits in a raw.githubusercontent.com path as it is."""

    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", ref) is not None


class ReleaseInstaller(NamedTuple):
    url: str
    environment: dict[str, str]
    # The tag the installer and the CLI come from, or None when they come from the moving `v0`.
    tag: Optional[str]


def release_installer(record: dict) -> ReleaseInstaller:
    """The released installer to run, the environment that points it at the release, and that release's tag.

    The installer, and the CLI it installs, come from one release tag: the
    newest GitHub release's, unless `PROJECTOR_REF` names one. A tag never
    moves, so no cache can serve an older copy of it. When the newest release
    cannot be read, the installer comes from `v0`, which every release moves:
    for Projector's own repository through projector.bot, which caches it for a
    few minutes. `PROJECTOR_REPO`, or a fork's archive, names the repository.
    """

    environment = dict(os.environ)
    repository = release_repository(record)
    if repository.lower() != UPSTREAM:
        environment["PROJECTOR_REPO"] = repository
    tag, reason = environment.get("PROJECTOR_REF"), ""
    if not tag:
        upgrade_step(f"finding the newest release of {repository}")
        tag, reason = release_tag(repository)
    if tag:
        environment["PROJECTOR_REF"] = tag
        url = f"{raw_url(repository, tag)}/install.sh"
    elif repository.lower() == UPSTREAM:
        url = INSTALLER_URL
    else:
        url = f"{raw_url(repository, 'v0')}/install.sh"
    url = environment.get("PROJECTOR_INSTALLER_URL") or url
    if reason:
        print(f"warning: could not read the newest release of {repository} ({reason}); upgrading with {url} "
              "instead, which can trail a new release by a few minutes", file=sys.stderr)
    return ReleaseInstaller(url, environment, tag)


def release_repository(record: dict) -> str:
    """owner/repo that a release install upgrades from: `PROJECTOR_REPO`, the fork it came from, or Projector's."""

    return os.environ.get("PROJECTOR_REPO") or github_repository(record.get("url", "")) or UPSTREAM


def raw_url(repository: str, ref: str) -> str:
    return f"https://raw.githubusercontent.com/{repository}/{ref}"


def upgrade_step(text: str) -> None:
    """Say on stderr what `upgrade` waits for next, since a host's `plugin list` alone can take a minute."""

    print(f"{text}...", file=sys.stderr, flush=True)


def fetch_installer(url: str, target: Path) -> None:
    try:
        with urlopen(url, timeout=30) as response:
            target.write_bytes(response.read())
    except OSError as error:
        raise EnvironmentError(f"cannot upgrade: could not download the installer from {url}: {error}") from error


def init_digests() -> dict[str, dict[str, str]]:
    """A digest of each thing `init` writes that a release can change, with the label that names it.

    `upgrade` compares these with the ones the command it installs computes,
    and a newer command can write something this one has never heard of, so
    each digest carries its own label. The instructions and the workflow are
    rendered for one fixed repository, which is enough to show a template
    change.
    """

    outputs = {
        "instructions": ("the Projector section in AGENTS.md and CLAUDE.md", instructions.render("docs/projects", ios=True)),
        "site-workflow": (f"the site workflow, {WORKFLOW_PATH}", summary.workflow_text("v0")),
        "clean-workflow": (f"the clean label workflow, {review.CLEAN_WORKFLOW_PATH}", review.clean_workflow_text()),
        "ci-review-workflow": (f"the CI review workflow, {ci.WORKFLOW_PATH}", ci.workflow_text("v0", {"claude": ""})),
        "permission-rules": (
            "the permission rules in your Claude Code settings and Codex rules",
            json.dumps([permissions.ALLOW, permissions.ASK, permissions.SUPERSEDED, permissions.RETIRED_ASK,
                        permissions.CODEX_RULES]),
        ),
    }
    return {name: {"label": label, "sha256": hashlib.sha256(text.encode()).hexdigest()}
            for name, (label, text) in outputs.items()}


def installed_init_digests() -> Optional[dict[str, dict[str, str]]]:
    """`init_digests` as the `project` on PATH computes them, or None when it cannot say.

    This process still runs the code the install replaced, so it asks the
    command you run `init` with next, which is also the one the installer
    reports on.
    """

    command = shutil.which("project")
    if command is None:
        return None
    try:
        result = subprocess.run([command, "version", "--init-digests"],
                                capture_output=True, text=True, timeout=30, check=True)
        digests = json.loads(result.stdout)["init"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(digests, dict) or not all(
        isinstance(entry, dict) and isinstance(entry.get("label"), str) and isinstance(entry.get("sha256"), str)
        for entry in digests.values()
    ):
        return None
    return digests


def installer_row(name: str, text: str, warn: bool = False) -> None:
    """Print a row as the installer prints its own, marking a warning the way its `warn_row` does."""

    if not warn:
        print(f"{name:<14} {text}")
    elif sys.stdout.isatty() and not os.environ.get("NO_COLOR"):
        print(f"\033[1;33m{name:<14} ⚠️  {text}\033[0m")
    else:
        print(f"{name:<14} ⚠️  {text}")


def report_init_changes(before: dict[str, dict[str, str]], succeeded: bool) -> None:
    """List what the install changed in what `init` writes, so you know whether to run it again.

    An install that failed can still have replaced the command, so its
    changes are listed too, but it claims neither that nothing changed nor
    that the command could not say.
    """

    after = installed_init_digests()
    if after is None:
        if succeeded:
            installer_row("init-unknown", "the project on PATH cannot say what project init writes -- run "
                          "project check in each repository that uses Projector", warn=True)
        return
    changed = [entry["label"] for name, entry in after.items() if before.get(name, {}).get("sha256") != entry["sha256"]]
    for label in changed:
        installer_row("init-changed", label)
    if changed:
        installer_row("init-needed", "run project init in each repository that uses Projector to write the changes "
                      "above", warn=True)
    elif succeeded:
        installer_row("init-current", "nothing project init writes changed")


class ReleaseCheck(NamedTuple):
    """The rows that say whether an install matches its release, and whether something does not.

    `current` says the install was skipped, because what was installed
    already matched the release.
    """

    rows: list[tuple[str, str, bool]]
    mismatched: bool
    current: bool = False


MISMATCHED = 1
UPGRADE_RETRIES = 5
UPGRADE_RETRY_SECONDS = 30
# The rows of `install.sh status` that name something the install left wrong, each with the command that fixes it.
MISMATCH_ROWS = {"cli-missing", "cli-stale", "plugin-absent", "plugin-stale", "plugin-ahead", "hooks-absent"}
# The rows it prints when it has no release version to compare with.
UNCOMPARED_ROWS = {"cli-installed", "plugin"}
# Rows that name something a host's install would change although its plugins
# match the release: a marketplace it moves off a checkout, and a gh-stack
# plugin it adds.
HOST_INSTALL_ROWS = {"from-checkout", "deps-absent"}
# The rows it prints for a `gh stack` extension that the `all` target would install or upgrade.
STACK_INSTALL_ROWS = {"stack-absent", "stack-stale"}
TARGET_SCOPES = {"all": {"cli", "claude", "codex"}, "cli": {"cli"}, "claude": {"claude"}, "codex": {"codex"}}


def installer_status(script: Path, environment: dict[str, str]) -> Optional[list[tuple[str, str]]]:
    """Each row the installer's `status` prints, as its name and its text, or None when `status` fails."""

    try:
        status = subprocess.run(["bash", str(script), "status"], env=environment, capture_output=True, text=True,
                                timeout=300, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if status.returncode != 0:
        return None
    rows = []
    for line in status.stdout.splitlines():
        name, _, text = line.partition(" ")
        rows.append((name, text.strip().removeprefix("⚠️").strip()))
    return rows


def row_scope(name: str, text: str) -> Optional[str]:
    """The target a `status` row reports on, `cli` or a host's name, or None for a row about neither."""

    if name.startswith("cli"):
        return "cli"
    if name.startswith(("plugin", "hooks-")) or name in HOST_INSTALL_ROWS | {"host-missing"}:
        return text.split(" ", 1)[0]
    return None


def release_name(tag: Optional[str]) -> str:
    return f"the {tag} release" if tag else "the newest release"


def unverified(release: str) -> ReleaseCheck:
    return ReleaseCheck([("unverified", f"could not compare what this upgrade installed with {release} -- "
                          "run project upgrade status to compare", True)], False)


def compare_release(rows: Optional[list[tuple[str, str]]], scopes: set[str], release: str) -> ReleaseCheck:
    """Compare the `status` rows of each target in `scopes` with the release, `verified` when all match.

    A host that is not installed is not a mismatch.
    """

    if rows is None:
        return unverified(release)
    seen, uncompared, mismatches = set(), False, []
    for name, text in rows:
        scope = row_scope(name, text)
        if scope not in scopes:
            continue
        seen.add(scope)
        if name in MISMATCH_ROWS:
            mismatches.append((name, text, True))
        uncompared = uncompared or name in UNCOMPARED_ROWS
    if mismatches:
        return ReleaseCheck([*mismatches, ("mismatch", f"what this upgrade installed does not match {release} -- "
                                           "run the command each row above names", True)], True)
    if uncompared or seen != scopes:
        return unverified(release)
    return ReleaseCheck([("verified", f"what this upgrade installed matches {release}", False)], False)


def check_release(script: Path, environment: dict[str, str], targets: list[str],
                  tag: Optional[str]) -> Optional[ReleaseCheck]:
    """Compare what the install left with its release, by the released installer's own `status`.

    `status` asks the `project` on PATH for its version, since this process
    still runs the command the install replaced, and asks each host for its
    plugins. A target the installer does not install, such as `status`, has
    nothing to check.
    """

    scopes = TARGET_SCOPES.get(targets[0] if targets else "all")
    if scopes is None:
        return None
    release = release_name(tag)
    upgrade_step(f"checking what this upgrade installed against {release}")
    return compare_release(installer_status(script, environment), scopes, release)


def current_install(script: Path, environment: dict[str, str], targets: list[str],
                    tag: Optional[str]) -> Optional[ReleaseCheck]:
    """A `current` check when the install would change nothing, or None when it would or cannot tell.

    It reads the same `status` as `check_release`, before the install
    instead of after it. Matching versions are not enough: the installer
    also moves a host's marketplace off a checkout, adds a host's gh-stack
    plugin, and for the `all` target installs or upgrades
    `gh stack`, so a row naming any of these means the install still has
    work to do.

    A host that is not installed matches nothing. The installer fails a
    target that names it, so only a host whose plugin matches the release
    counts as current: every host a single target names, and at least one
    for `all`, whose install skips a missing host and fails when both are.
    """

    target = targets[0] if targets else "all"
    scopes = TARGET_SCOPES.get(target)
    if scopes is None:
        return None
    release = release_name(tag)
    upgrade_step(f"comparing what is installed with {release}")
    rows = installer_status(script, environment)
    if rows is None or compare_release(rows, scopes, release).rows[0][0] != "verified":
        return None
    hosts = scopes - {"cli"}
    current_hosts = {row_scope(name, text) for name, text in rows if name == "plugin-current"} & hosts
    if hosts and (not current_hosts if target == "all" else current_hosts != hosts):
        return None
    for name, text in rows:
        if name in HOST_INSTALL_ROWS and row_scope(name, text) in scopes:
            return None
        if target == "all" and name in STACK_INSTALL_ROWS:
            return None
    force = shlex.join(["project", "upgrade", "--force", *targets])
    return ReleaseCheck([("current", f"what is installed already matches {release}, so nothing was installed -- "
                          f"run {force} to install it again", False)], False, current=True)


def run_installer(record: dict, targets: list[str], skip_current: bool) -> tuple[int, Optional[ReleaseCheck]]:
    """Run the installer from anywhere, with the same targets and output, and check a release install.

    Installation belongs to the installer, which already knows how to place
    the CLI and each host plugin, so nothing here decides what an upgrade is.
    A checkout install runs the checkout's `install.sh`. Any other install --
    from a release archive or a Git URL -- downloads the released installer
    and runs that, which reinstalls from the newest release without git, and
    then checks what it installed against that release. With `skip_current`,
    a release install that already matches the release installs nothing,
    because reinstalling every piece takes minutes and changes nothing.
    """

    source = checkout(record)
    if source is not None:
        script = source / "install.sh"
        if not script.is_file():
            raise EnvironmentError(f"cannot upgrade: {script} does not exist")
        command = [str(script), *targets]
        print(f"+ {shlex.join(command)}", file=sys.stderr)
        return subprocess.run(command, check=False).returncode, None
    url, environment, tag = release_installer(record)
    with tempfile.TemporaryDirectory(prefix="projector-upgrade-") as scratch:
        script = Path(scratch) / "install.sh"
        upgrade_step(f"downloading the installer from {url}")
        fetch_installer(url, script)
        current = current_install(script, environment, targets, tag) if skip_current else None
        if current is not None:
            return 0, current
        chosen = [f"{name}={shlex.quote(environment[name])}" for name in ("PROJECTOR_REPO", "PROJECTOR_REF")
                  if name in environment and environment[name] != os.environ.get(name)]
        print(f"+ curl -fsSL {url} | {' '.join([*chosen, 'bash'])} -s -- {shlex.join(targets)}".rstrip(),
              file=sys.stderr)
        code = subprocess.run(["bash", str(script), *targets], env=environment, check=False).returncode
        return code, check_release(script, environment, targets, tag) if code == 0 else None


def run_upgrade(targets: list[str], force: bool = False) -> int:
    """Run the installer, list what it changed in what `init` writes, and say whether it matches the release.

    Without `force`, a release install that already matches the release says
    so and installs nothing. Only the first attempt checks, because a retry
    follows an install that left a plugin ahead of the release.
    """

    record = install_record()
    # `install.sh cli` rewrites this package under the running interpreter,
    # templates included, so what `init` writes is read before it runs.
    # Everything else this process still needs is imported already, so nothing
    # after it reaches for a file the reinstall is in the middle of replacing.
    before = init_digests()
    for attempt in range(UPGRADE_RETRIES + 1):
        code, check = run_installer(record, targets, skip_current=not force and attempt == 0)
        if check is not None and check.current:
            installer_row(*check.rows[0])
            return code
        mismatches = {name for name, _, _ in check.rows if name in MISMATCH_ROWS} if check else set()
        if (code != 0 or mismatches != {"plugin-ahead"} or os.environ.get("PROJECTOR_REF")
                or attempt == UPGRADE_RETRIES):
            break
        installer_row("retrying", f"a plugin is newer than the published release -- trying the upgrade again in "
                      f"{UPGRADE_RETRY_SECONDS}s ({attempt + 1}/{UPGRADE_RETRIES})")
        sys.stdout.flush()
        time.sleep(UPGRADE_RETRY_SECONDS)
    report_init_changes(before, code == 0)
    if check is None:
        return code
    for row in check.rows:
        installer_row(*row)
    return MISMATCHED if check.mismatched else code


RELEASE_CHECK_SECONDS = 24 * 60 * 60
RELEASE_CHECK_TIMEOUT = 2


def release_manifest_url(record: dict) -> str:
    """The plugin manifest of the release `upgrade` would install, which carries the CLI's version too."""

    return f"{raw_url(release_repository(record), os.environ.get('PROJECTOR_REF', 'v0'))}/.claude-plugin/plugin.json"


def release_cache_file() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME")
    return (Path(cache) if cache else Path.home() / ".cache") / "projector" / "release.json"


def fetch_release_version(url: str) -> Optional[str]:
    """The manifest's version, or None when it does not arrive within RELEASE_CHECK_TIMEOUT.

    `urlopen`'s timeout bounds each socket operation rather than the fetch,
    and name resolution has none, so the fetch runs in a daemon thread that
    the command stops waiting for.
    """

    versions: list[str] = []

    def fetch() -> None:
        try:
            with urlopen(url, timeout=RELEASE_CHECK_TIMEOUT) as response:
                manifest = json.loads(response.read())
        except (OSError, ValueError, http.client.HTTPException):
            return
        version = manifest.get("version") if isinstance(manifest, dict) else None
        if isinstance(version, str):
            versions.append(version)

    worker = threading.Thread(target=fetch, daemon=True)
    worker.start()
    worker.join(RELEASE_CHECK_TIMEOUT)
    return versions[0] if versions else None


def cached_release(path: Path, url: str) -> tuple[float, Optional[str]]:
    """When `url` was last checked and the version it gave, or (0, None) when it never was."""

    try:
        cached = json.loads(path.read_text())
        if cached["url"] == url:
            version = cached["version"]
            return float(cached["checked"]), version if isinstance(version, str) else None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return 0.0, None


def record_release(path: Path, url: str, version: Optional[str]) -> bool:
    """Cache `version` as checked now, and say whether the cache could be written."""

    # Parallel commands, such as a session's reviewer subagents, write this at
    # once, so each writes its own file and renames it into place.
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        scratch = path.with_name(f"{path.name}.{os.getpid()}")
        scratch.write_text(json.dumps({"url": url, "checked": time.time(), "version": version}))
        scratch.replace(path)
    except OSError:
        return False
    return True


def latest_release(url: str) -> Optional[str]:
    """The version of the release at `url`, fetched at most once a day.

    One command a day waits up to RELEASE_CHECK_TIMEOUT for the fetch. The
    check is recorded before the fetch, so a failed fetch waits a day like a
    successful one, and a cache that cannot be written skips the fetch
    rather than repeating it on every command. `PROJECTOR_OFFLINE` skips the
    fetch and answers from the cache.
    """

    path = release_cache_file()
    checked, version = cached_release(path, url)
    if os.environ.get("PROJECTOR_OFFLINE") or 0 <= time.time() - checked < RELEASE_CHECK_SECONDS:
        return version
    if not record_release(path, url, version):
        return version
    fetched = fetch_release_version(url)
    if fetched is not None and fetched != version:
        record_release(path, url, fetched)
        return fetched
    return version


def newer_release(release: str, installed: str) -> bool:
    """Whether `release` is later than `installed`; never when either is not plain dotted numbers, like `unknown`."""

    orders = [tuple(map(int, version.split("."))) for version in (release, installed)
              if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version)]
    return len(orders) == 2 and orders[0] > orders[1]


def warn_of_stale_release() -> None:
    """Say on stderr when this command is older than the release `upgrade` would install.

    Every Projector skill runs this command, so the line reaches the agent
    using an old install without any skill text of its own. A checkout
    install is left to `install.sh status`, which compares it with the
    checkout rather than a release.
    """

    try:
        record = install_record()
    except (EnvironmentError, ValueError):
        return
    if "dir_info" in record:
        return
    installed = distribution_version()
    release = latest_release(release_manifest_url(record))
    if release is not None and newer_release(release, installed):
        print(
            f"warning: project {installed} is behind the {release} release;"
            " run 'project upgrade' to update the CLI and the Projector plugins",
            file=sys.stderr,
        )


class CommandFirst(argparse.ArgumentParser):
    """`project`'s own parser, which refuses an option before the command, `--` and `--help` included.

    Each command's ask rule, such as `Bash(project init *)`, matches a command
    line only when the command comes first.
    """

    def parse_known_args(self, args=None, namespace=None):  # noqa: D102
        args = sys.argv[1:] if args is None else list(args)
        if args and args[0].startswith("-"):
            self.error(f"{args[0]}: options go after the command, as in `project init --root .`; for the version "
                       "or the help, run `project version` or `project help`")
        return super().parse_known_args(args, namespace)


def parser() -> argparse.ArgumentParser:
    root_option = argparse.ArgumentParser(add_help=False)
    root_option.add_argument("--root", type=Path, help="Git repository root")
    store_options = argparse.ArgumentParser(add_help=False, parents=[root_option])
    store_options.add_argument(
        "--projects-dir",
        type=Path,
        help="project directory, relative to the Git root unless absolute",
    )
    result = CommandFirst(prog="project", add_help=False)
    # A plain parser for each command, which takes the options that follow the command's name.
    subcommands = result.add_subparsers(dest="command", required=True, parser_class=argparse.ArgumentParser)

    init = subcommands.add_parser(
        "init", help="adopt the project convention; outside a repository, set up only the permission rules",
        parents=[store_options],
    )
    site_choice = init.add_mutually_exclusive_group()
    site_choice.add_argument(
        "--site",
        action="store_true",
        default=None,
        help="require the Projector site to be set up, failing if it cannot be (default: set it up when possible)",
    )
    site_choice.add_argument(
        "--no-site", action="store_false", dest="site", help="leave the GitHub Pages site and its workflow alone"
    )
    init.add_argument("--action-ref", default="v0", help="the projector tag or commit the site workflow runs")
    init.add_argument(
        "--url",
        help="serve the GitHub Pages site at this custom domain, such as https://projects.example.com, and link the "
        "repository's website to it",
    )
    review_choice = init.add_mutually_exclusive_group()
    review_choice.add_argument(
        "--require-review",
        action="store_true",
        default=None,
        help="this repository relies on Projector alone: require a clean review of the current head before "
        "merge, through a ruleset, the clean label's workflow, and the status on heads already signed off "
        "(default: ask at a terminal)",
    )
    review_choice.add_argument(
        "--no-require-review", action="store_false", dest="require_review",
        help="record that this repository requires no Projector review before merge, so init stops asking",
    )
    ci_choice = init.add_mutually_exclusive_group()
    ci_choice.add_argument(
        "--ci-review",
        action="store_true",
        default=None,
        help=f"review this repository's pull requests in GitHub Actions: write {ci.WORKFLOW_PATH}, record the "
        "settings, and set the agents' credential secrets (default: ask at a terminal)",
    )
    ci_choice.add_argument(
        "--no-ci-review", action="store_false", dest="ci_review",
        help="record that this repository's pull requests get no review in GitHub Actions, so init stops asking",
    )
    init.add_argument("--ci-agents", help="the agents that review in GitHub Actions, separated by commas, from "
                                          f"{', '.join(ci.AGENTS)}, each as agent=model to name its model, which "
                                          "codex needs (default: review.ci_agents, then claude)")
    init.add_argument("--ci-app", metavar="SLUG",
                      help="post CI reviews as this public GitHub App, whose private key init asks for as the "
                           f"{ci.APP_KEY} secret, or {ci.HOSTED_APP} for the hosted service's app, which needs no "
                           "key (default: review.ci_app, then github-actions[bot])")
    init.add_argument("--ci-credential", choices=ci.KINDS,
                      help="the credential secret init asks for when an agent has none, or runner, for a "
                           "credential your own runner holds, which the workflow passes no secret for (default: "
                           "review.ci_credential, then subscription for claude and api-key for codex)")
    init.add_argument("--ci-runs-on", metavar="LABELS",
                      help="run the CI reviews on your own runners with these labels, separated by commas, such as "
                           f"self-hosted,linux (default: review.ci_runs_on, then {ci.HOSTED})")
    init.add_argument("--ci-effort", metavar="LEVEL",
                      help="the reasoning effort every CI review agent runs at, such as medium, which each agent "
                           "must accept (default: review.ci_effort, then the action's default, high)")
    rule_choice = init.add_mutually_exclusive_group()
    rule_choice.add_argument(
        "--publish-rule",
        action="store_true",
        default=None,
        help=f"add rules allowing {permissions.COMMANDS} to your Claude Code settings and Codex rules, even "
        "without a terminal (default: add them when run at a terminal)",
    )
    rule_choice.add_argument(
        "--no-publish-rule", action="store_false", dest="publish_rule",
        help="leave your Claude Code settings and Codex rules alone",
    )
    add_output(init)

    listing = subcommands.add_parser("list", help="list projects", parents=[store_options])
    listing.add_argument("--status", choices=STATUSES)
    listing.add_argument("--priority", choices=PRIORITIES)
    listing.add_argument("--owner", help="only the projects this person owns, ignoring case")
    add_output(listing)

    show = subcommands.add_parser("show", help="show one project", parents=[store_options])
    show.add_argument("project")
    add_output(show)

    search = subcommands.add_parser("search", help="search project content", parents=[store_options])
    search.add_argument("query")
    search.add_argument("--status", choices=STATUSES)
    search.add_argument("--priority", choices=PRIORITIES)
    add_output(search)

    create = subcommands.add_parser("create", help="create a project", parents=[store_options])
    create.add_argument("project")
    create.add_argument("--status", choices=STATUSES, default="draft")
    create.add_argument("--priority", choices=PRIORITIES, default="later")
    create.add_argument("--parent")
    create.add_argument("--no-edit", action="store_true")
    add_output(create)

    edit = subcommands.add_parser("edit", help="open a project plan", parents=[store_options])
    edit.add_argument("project")

    status = subcommands.add_parser("status", help="change project status", parents=[store_options])
    status.add_argument("project")
    status.add_argument("status", choices=STATUSES)
    add_output(status)

    priority = subcommands.add_parser("priority", help="change project priority", parents=[store_options])
    priority.add_argument("project")
    priority.add_argument("priority", choices=PRIORITIES)
    add_output(priority)

    owner = subcommands.add_parser("owner", help="set or clear a project's owner", parents=[store_options])
    owner.add_argument("project")
    owner_value = owner.add_mutually_exclusive_group(required=True)
    owner_value.add_argument("owner", nargs="?", help="who owns the project, preferably a GitHub login")
    owner_value.add_argument("--clear", action="store_true", help="remove the owner field")
    add_output(owner)

    done = subcommands.add_parser("done", help="mark a project completed", parents=[store_options])
    done.add_argument("project")
    add_output(done)

    add_output(subcommands.add_parser("check", help="validate all projects", parents=[store_options]))

    config = subcommands.add_parser("config", help="read and change layered configuration")
    config_commands = config.add_subparsers(dest="config_command", required=True)

    config_get = config_commands.add_parser("get", help="print one value", parents=[root_option])
    config_get.add_argument("key", help="dotted key, for example review.username")
    config_get.add_argument("--default", help="printed when the key is unset")
    add_output(config_get)

    config_set = config_commands.add_parser(
        "set", help="set one value in one configuration file", parents=[root_option]
    )
    config_set.add_argument("key", help="a key Projector reads, for example watch.auto_start")
    config_set.add_argument("value", help="true or false, a whole number, or text, as the key takes")
    add_config_file(config_set)
    add_output(config_set)

    config_unset = config_commands.add_parser(
        "unset", help="remove one value from one configuration file", parents=[root_option]
    )
    config_unset.add_argument("key", help="a key Projector reads, or any other key the file sets")
    add_config_file(config_unset)
    add_output(config_unset)

    config_list = config_commands.add_parser("list", help="print the merged configuration", parents=[root_option])
    add_output(config_list)

    config_paths = config_commands.add_parser(
        "paths", help="print the files that contribute, lowest precedence first", parents=[root_option]
    )
    add_output(config_paths)

    config_allow = config_commands.add_parser(
        "allow", help="allow a destination a committed file sets, in a terminal, or list or remove approvals",
        parents=[root_option],
    )
    config_allow.add_argument("key", nargs="?", help="a destination setting, such as agent.relay")
    config_allow.add_argument("value", nargs="?", help="the value to allow, as the committed file sets it")
    allow_mode = config_allow.add_mutually_exclusive_group()
    allow_mode.add_argument("--list", action="store_true", help="print your approvals and the file each was for")
    allow_mode.add_argument("--remove", action="store_true", help="remove the approval of the key and value")
    add_output(config_allow)

    upgrade = subcommands.add_parser("upgrade", help="run the checkout's install.sh from anywhere")
    upgrade.add_argument(
        "target",
        nargs="*",
        help="install.sh target: all (its default), cli, claude, codex, or status",
    )
    upgrade.add_argument(
        "--force",
        action="store_true",
        help="install the release again even when what is installed already matches it",
    )

    summary_parser = subcommands.add_parser("summary", help="write and publish pull request summaries")
    summary_commands = summary_parser.add_subparsers(dest="summary_command", required=True)
    summary_init = summary_commands.add_parser(
        "init", help="write a skeleton summary for a pull request, or copy its newest published summary"
    )
    summary_init.add_argument("--repo", required=True, help="OWNER/NAME")
    summary_init.add_argument("--pr", required=True, type=int)
    summary_init.add_argument("--summary", required=True)
    summary_init.add_argument("--diff", help="read the diff from this file instead of GitHub")
    summary_init.add_argument(
        "--from-published", action="store_true",
        help="copy the pull request's newest summary from the summaries ref instead of writing a skeleton",
    )
    summary_init.add_argument(
        "--remote", help="with --from-published, the remote whose summaries ref to fetch (default: origin)"
    )
    summary_init.add_argument(
        "--head", help="with --from-published, copy the summary of the head whose SHA starts with this"
    )
    summary_init.add_argument(
        "--checkout", type=Path,
        help="with --from-published, the checkout to read the summaries ref in, in place of a `cd` (default: the "
             "repository containing this directory)",
    )
    summary_refresh = summary_commands.add_parser(
        "refresh", help="bring a summary up to its pull request's current head and base, and say what changed"
    )
    summary_refresh.add_argument("--summary", required=True)
    summary_refresh.add_argument("--diff", help="read the diff from this file instead of GitHub")
    summary_publish = summary_commands.add_parser(
        "publish", help="commit a summary to the hidden summaries ref and start a site build"
    )
    summary_publish.add_argument("--summary", required=True)
    summary_publish.add_argument("--remote", default="origin")
    summary_publish.add_argument(
        "--checkout", type=Path,
        help="the checkout to publish from, in place of a `cd` (default: the repository containing this directory)",
    )
    summary_publish.add_argument("--diff", help="publish the diff from this file instead of fetching it from GitHub")
    summary_publish.add_argument(
        "--pr", type=int, help="refuse the summary unless it is of this pull request, as a summary another job wrote"
    )
    summary_publish.add_argument(
        "--no-dispatch", action="store_true", help="push the summary without starting the workflow"
    )
    summary_publish.add_argument(
        "--no-describe", action="store_true",
        help="publish and comment the link as usual, but leave the pull request's description alone",
    )
    summary_publish.add_argument(
        "--local", action="store_true",
        help="commit the summary to this checkout's summaries ref for `site serve` to preview, and push nothing "
        "(the default when the repository does not host its site)",
    )

    review_parser = subcommands.add_parser("review", help="the mechanical steps of a pull request review")
    review_commands = review_parser.add_subparsers(dest="review_command", required=True)
    review_setup = review_commands.add_parser(
        "setup", help="fetch a pull request's head into a scratch worktree and post the start comment"
    )
    review_move = review_commands.add_parser(
        "move", help="follow a head that moved mid-review and update the start comment in place"
    )
    review_census = review_commands.add_parser("census", help="count a pull request's Projector finding threads")
    review_settle = review_commands.add_parser(
        "settle", help="reply on a Projector finding thread with the verify marker, as the reviewer, and resolve or "
                       "unresolve the thread as the result asks"
    )
    review_release = review_commands.add_parser(
        "release", help="clear a pull request's review lock when no review is running"
    )
    review_finish = review_commands.add_parser(
        "finish", help="end a review on this machine: delete its start comments that no longer mean a review in "
                       "progress, and remove its scratch worktrees, locks, and state"
    )
    review_prune = review_commands.add_parser(
        "prune", help="find the scratch worktrees no review needs, such as earlier heads' and closed pull "
                      "requests', and remove them with --apply"
    )
    review_prune.add_argument("--repo", help="owner/name: sweep only this repository's worktrees (default: all)")
    review_prune.add_argument("--state-dir", type=Path,
                              help="where review state and worktrees live "
                                   "(default: $XDG_STATE_HOME/projector/reviews)")
    review_prune.add_argument("--apply", action="store_true",
                              help="remove what the sweep finds; without it, only list it")
    add_output(review_prune)
    review_publish = review_commands.add_parser(
        "publish", help="check and submit the review, sign the head off with its labels and status, and delete the "
                        "start comment"
    )
    review_gate = review_commands.add_parser(
        "gate", help="run the repository's review.gate command in the review's worktree, on a trusted head only"
    )
    review_interdiff = review_commands.add_parser(
        "interdiff", help="measure the change since this loop's last full review and check whether the head may "
                          "have an incremental review"
    )
    add_output(review_commands.add_parser(
        "rules", help=f"report whether your settings allow {permissions.COMMANDS}"
    ))
    review_commands.add_parser(
        "workflow", help=f"print the {review.CLEAN_WORKFLOW_PATH} that project init writes, to compare with yours"
    )
    review_ci_workflow = review_commands.add_parser(
        "ci-workflow", help=f"print the {ci.WORKFLOW_PATH} that project init --ci-review writes, to compare with yours"
    )
    review_ci_workflow.add_argument("--agents", help="the agents, separated by commas, each as agent=model to "
                                                     "name its model (default: review.ci_agents, then claude)")
    review_ci_workflow.add_argument("--action-ref", default="v0", help="the projector tag or commit the workflow "
                                                                       "runs (default: v0)")
    review_ci_workflow.add_argument("--app", metavar="SLUG", help="the public GitHub App the reviews post as, or "
                                                                  f"{ci.HOSTED_APP} for the hosted service's app "
                                                                  "(default: review.ci_app, then github-actions[bot])")
    review_ci_workflow.add_argument("--runs-on", metavar="LABELS",
                                    help="the labels of the runners the reviews run on, separated by commas "
                                         f"(default: review.ci_runs_on, then {ci.HOSTED})")
    review_ci_workflow.add_argument("--credential", choices=ci.KINDS,
                                    help="runner passes no credential secret, for a runner that holds its own "
                                         "(default: review.ci_credential)")
    review_ci_workflow.add_argument("--effort", metavar="LEVEL",
                                    help="the reasoning effort every agent runs at (default: review.ci_effort, "
                                         "then the action's default, high)")
    review_status = review_commands.add_parser(
        "status", help="report the newest Projector verdict on a pull request's current head"
    )
    review_suggestions = review_commands.add_parser(
        "suggestions", help="list the suggestions the newest Projector reviews of a pull request's current head "
                            "give, for fix-pr to implement or defer"
    )
    review_follow_ups = review_commands.add_parser(
        "follow-ups", help="list the follow-ups Projector reviews of a pull request give, at any head, for fix-pr "
                           "to take on once it merges"
    )
    review_hold = review_commands.add_parser(
        "hold", help="convert your pull request to a draft while you build a change for it"
    )
    review_ready = review_commands.add_parser(
        "ready", help="mark your pull request ready for review once your work on it is done"
    )
    review_run = review_commands.add_parser(
        "run", help="review a pull request's head with an agent and no session, as a CI job does"
    )
    review_run.add_argument("pr", type=int, help="the pull request number")
    review_run.add_argument("--model", required=True, help="the model the agent runs, which names its review")
    review_run.add_argument("--agent", help="claude, codex, or command, which runs the command review.runner names "
                                            "(default: review.runner, then claude)")
    review_run.add_argument("--effort", default=headless.DEFAULT_EFFORT,
                            help=f"the reasoning effort the agent runs at (default: {headless.DEFAULT_EFFORT})")
    review_run.add_argument("--permission-mode", choices=headless.MODES, default="auto",
                            help="auto lets the agent's own judgment decide what no rule covers; allowlist refuses it "
                                 "(default: auto)")
    review_run.add_argument("--timeout", type=float, default=headless.DEFAULT_TIMEOUT_MINUTES, metavar="MINUTES",
                            help=f"the agent's time limit (default: {headless.DEFAULT_TIMEOUT_MINUTES})")
    review_run.add_argument("--rereview", action="store_true",
                            help="review a head this reviewer and model already reviewed")
    review_run.add_argument("--loop", default=headless.DEFAULT_LOOP,
                            help=f"the id that keys the record of published reviews (default: {headless.DEFAULT_LOOP})")
    review_run.add_argument("--plugin-dir", type=Path, help="load Projector's Claude Code plugin from this checkout")
    review_run.add_argument("--checkout", type=Path,
                            help="the checkout of the repository (default: the repository containing this directory)")
    for command in (review_status, review_suggestions, review_follow_ups):
        command.add_argument("pr", type=int, help="the pull request number")
        command.add_argument("--repo", help="owner/name (default: the review set up for this pull request, then "
                                            "this checkout's origin)")
        command.add_argument("--reviewer", help="a GitHub login whose reviews count beside the repository's owner, "
                                                "members, and collaborators (default: review.username, then you)")
        command.add_argument("--state-dir", type=Path,
                             help="where review state lives (default: $XDG_STATE_HOME/projector/reviews)")
        add_output(command)
    for command in (review_hold, review_ready):
        command.add_argument("pr", type=int, help="the pull request number")
        command.add_argument("--repo", help="owner/name (default: this checkout's origin, never a review set up here)")
        add_output(command)
    for command in (review_setup, review_move, review_census, review_settle, review_release, review_finish,
                    review_publish, review_gate, review_interdiff):
        command.add_argument("pr", type=int, help="the pull request number")
        command.add_argument("--repo", help="owner/name (setup: must match the checkout's origin; "
                             "later: default the review set up for this pull request)")
        command.add_argument("--state-dir", type=Path,
                             help="where review state and locks live (default: $XDG_STATE_HOME/projector/reviews)")
        command.add_argument("--loop", help="the reviewing session's id, which keys its record of published reviews")
        add_output(command)
    review_setup.add_argument("--checkout", type=Path,
                              help="the source checkout to fetch into (default: the repository containing "
                                   "this directory)")
    review_setup.add_argument("--reviewer", help="the GitHub login that posts (default: review.username, then you)")
    review_setup.add_argument("--model", required=True,
                              help="the model ID of this session, which names the start comment and keys the "
                                   "review's state")
    for command in (review_move, review_census, review_settle, review_release, review_finish, review_publish,
                    review_gate, review_interdiff):
        command.add_argument("--model", help="the model whose review this is (default: the one model with a review "
                                             "of this pull request set up here)")
    review_settle.add_argument("--thread", required=True, help="the finding thread's id, as `census --json` lists it")
    review_settle.add_argument("--result", required=True, choices=tuple(review.SETTLED),
                               help="how the finding stands at the head under review: fixed, accepted, and "
                                    "withdrawn resolve the thread, reopened unresolves it, and kept leaves it open")
    review_settle.add_argument("--body", type=Path, required=True,
                               help="the reply's text, without the marker, which settle writes")
    review_setup.add_argument("--rereview", action="store_true",
                              help="a re-review of a head this loop already published a verdict on")
    review_setup.add_argument("--replace", type=int, metavar="COMMENT_ID",
                              help="the start comment of this model's that a stopped session left: check that it is "
                                   "one, and delete it once this review is set up in its place")
    review_finish.add_argument("--force", action="store_true",
                               help="discard a review that is set up and unpublished, as when its pull request "
                                    "closed")
    review_publish.add_argument("--verdict", choices=("clean", "changes-requested"),
                                help="the verdict the signature line and marker carry (required without "
                                     "--incremental)")
    review_publish.add_argument("--body", type=Path, required=True,
                                help="the review below its signature line, with {census} and optionally "
                                     "{took}, {seconds}, {sha}, {short_sha}; with --incremental, at most 600 "
                                     "characters on what changed and what you checked, with no {census}")
    review_publish.add_argument("--threads", type=Path,
                                help="a JSON list of findings, each {path, line, priority, body}")
    review_publish.add_argument("--covered",
                                help="files read over files changed, such as 12/12 (required without --incremental)")
    review_publish.add_argument("--second-verdict", type=int, metavar="REVIEW_ID",
                                help="outside a loop, the earlier verdict a user agreed to publish beside")
    review_publish.add_argument("--incremental", action="store_true",
                                help="publish a clean incremental review of the change since this loop's last "
                                     "full review, when `project review interdiff` allows one")
    review_interdiff.add_argument("--since-move", action="store_true",
                                  help="measure the change since the head the review moved from, for a review "
                                       "that `project review move` carried to a new head")

    add_inbox_parser(subcommands)
    subcommands.add_parser("console", help="list every live session in a terminal, and answer or discuss each one's "
                                           "inbox items and pull requests")
    add_ios_parser(subcommands)
    add_watch_parser(subcommands)
    add_agent_parser(subcommands)
    add_hosted_parser(subcommands)
    worktree = subcommands.add_parser("worktree", help="print the folder of the worktree that has a branch, or a "
                                                       "pull request's branch, checked out")
    worktree.add_argument("target", metavar="branch-or-number",
                          help="a branch, or the number of a pull request of origin's repository")
    preview = subcommands.add_parser("preview", help="print the URL of a pull request's Vercel preview: the branch's "
                                                     "preview that Vercel's comment names, or else the head's "
                                                     "newest successful Vercel build")
    preview.add_argument("target", metavar="owner/repo#number", help="the pull request, or its URL")

    site = subcommands.add_parser("site", help="build, serve, or host the Projector site for a repository")
    site_commands = site.add_subparsers(dest="site_command", required=True)
    # Without abbreviations, --prepare and --allow-prepare are always spelled in
    # full, so the ask rule `init` adds for them matches every spelling.
    site_build = site_commands.add_parser(
        "build", help="build the site from projects, published reviews, artifacts, and docs", allow_abbrev=False
    )
    site_build.add_argument("--out", required=True)
    site_build.add_argument("--summaries", help="directory holding <number>/<head>/summary.json files")
    site_build.add_argument(
        "--repo-root", help="checkout whose README.md and docs/ the site serves (default: this repository)"
    )
    site_build.add_argument(
        "--base", default="/", help="the path the site is served under, such as /projector/ (default: /)"
    )
    site_build.add_argument(
        "--check-visibility",
        action="store_true",
        help="refuse to build when a private repository's Pages site is public, as a deploy must",
    )
    site_build.add_argument(
        "--prepare", metavar="COMMAND",
        help="run this shell command in the checkout before building, instead of site.prepare",
    )
    site_build.add_argument("--no-prepare", action="store_true", help="skip site.prepare")
    site_build.add_argument(
        "--allow-prepare", action="store_true",
        help="allow this checkout's site.prepare command, and remember it until the command changes",
    )
    site_page = site_commands.add_parser("page", help="build one summary page from a summary")
    site_page.add_argument("--summary", required=True)
    site_page.add_argument("--out", required=True)
    site_page.add_argument("--diff", help="read the diff from this file instead of GitHub")
    site_page.add_argument(
        "--at-head", action="store_true", help="build the summary's recorded head even if the pull request moved"
    )
    site_status = site_commands.add_parser(
        "status", help="say whether a repository hosts the site, and print its URL if so"
    )
    site_status.add_argument("--repo", required=True, help="OWNER/NAME")
    site_status.add_argument("--pr", type=int, help="print the URL of this pull request's review")
    site_serve = site_commands.add_parser(
        "serve", help="build the site and serve it over HTTP, rebuilding as its sources change", allow_abbrev=False
    )
    site_serve.add_argument("--port", type=int, default=8000, help="the port to listen on (default: 8000; 0 picks one)")
    site_serve.add_argument(
        "--host", default="127.0.0.1", help="the address to listen on (default: 127.0.0.1, this machine only)"
    )
    site_serve.add_argument("--base", default="/", help="the path to serve the site under (default: /)")
    site_serve.add_argument(
        "--repo-root", help="checkout whose README.md and docs/ the site serves (default: this repository)"
    )
    site_serve.add_argument(
        "--summaries", help="directory holding <number>/<head>/summary.json files, instead of the summaries ref"
    )
    site_serve.add_argument("--remote", default="origin", help="the remote to fetch reviews and artifacts from (default: origin)")
    site_serve.add_argument("--no-fetch", action="store_true", help="serve cached reviews and artifacts without fetching")
    site_serve.add_argument("--no-watch", action="store_true", help="build once instead of rebuilding on changes")
    site_serve.add_argument(
        "--prepare", metavar="COMMAND",
        help="run this shell command in the checkout before building, instead of site.prepare",
    )
    site_serve.add_argument("--no-prepare", action="store_true", help="skip site.prepare")
    site_serve.add_argument(
        "--allow-prepare", action="store_true",
        help="allow this checkout's site.prepare command, and remember it until the command changes",
    )
    site_workflow = site_commands.add_parser(
        "workflow", help="print or write the workflow file for the default branch"
    )
    site_workflow.add_argument("--action-ref", default="v0", help="the projector tag or commit the workflow runs")
    site_workflow.add_argument("--write", action="store_true", help=f"write {WORKFLOW_PATH} in this checkout")
    site_workflow.add_argument("--force", action="store_true",
                               help=f"with --write, replace {WORKFLOW_PATH} even if it was edited by hand")
    site_workflow.add_argument(
        "--branch", help="the default branch whose README and docs changes rebuild the site (default: origin's)"
    )

    artifacts = subcommands.add_parser("artifact", help="create, recover, and publish versioned interactive pages")
    artifact_commands = artifacts.add_subparsers(dest="artifact_command", required=True)
    artifact_init = artifact_commands.add_parser("init", help="create a bundle or recover saved source")
    artifact_init.add_argument("id")
    artifact_init.add_argument("--dir", type=Path, required=True)
    artifact_init.add_argument("--title")
    artifact_init.add_argument("--description", default="")
    artifact_init.add_argument("--from-published", action="store_true")
    artifact_init.add_argument("--version")
    artifact_list = artifact_commands.add_parser("list", help="list artifacts or an artifact's versions")
    artifact_list.add_argument("--id")
    add_output(artifact_list)
    artifact_publish = artifact_commands.add_parser("publish", help="save a bundle on the hidden artifacts ref")
    artifact_publish.add_argument("--dir", type=Path, required=True)
    artifact_publish.add_argument("--local", action="store_true")
    artifact_publish.add_argument("--no-dispatch", action="store_true")
    artifact_publish.add_argument("--session", help="add the saved artifact to this session's panel")
    artifact_panel = artifact_commands.add_parser("panel", help="list this session's visible artifacts")
    artifact_panel.add_argument("--session")
    add_output(artifact_panel)
    artifact_open = artifact_commands.add_parser("open", help="open an artifact, using a local preview when needed")
    artifact_open.add_argument("id")
    artifact_open.add_argument("--print-url", action="store_true")
    artifact_attach = artifact_commands.add_parser("attach", help="add a saved artifact to this session's panel")
    artifact_attach.add_argument("id")
    artifact_attach.add_argument("--session")
    artifact_dismiss = artifact_commands.add_parser("dismiss", help="hide an artifact from one session's panel")
    artifact_dismiss.add_argument("id")
    artifact_dismiss.add_argument("--session")
    artifact_restore = artifact_commands.add_parser("restore", help="bring a dismissed artifact back to the panel")
    artifact_restore.add_argument("id")
    artifact_restore.add_argument("--session")
    for command in (artifact_init, artifact_list, artifact_publish, artifact_panel, artifact_open, artifact_attach,
                    artifact_dismiss, artifact_restore):
        command.add_argument("--checkout", type=Path)
        command.add_argument("--remote", default="origin")
    for command in (artifact_init, artifact_list):
        command.add_argument("--no-fetch", action="store_true")
    site_build.add_argument("--artifacts", type=Path, help="directory holding saved artifact versions")
    site_serve.add_argument("--artifacts", type=Path, help="source bundle to preview over saved artifacts")

    version = subcommands.add_parser("version", help="print the version of this command")
    # Where this command's package lives, which `install.sh status` diffs against the checkout.
    version.add_argument("--package-dir", action="store_true", help=argparse.SUPPRESS)
    # What this command's `init` writes, which `upgrade` asks the command it installs for.
    version.add_argument("--init-digests", action="store_true", help=argparse.SUPPRESS)
    help_command = subcommands.add_parser("help", help="print this help, or one command's")
    help_command.add_argument("topic", nargs="*", metavar="command", help="the command, such as init or review publish")
    return result


def add_output(command: argparse.ArgumentParser) -> None:
    command.add_argument("--json", action="store_true", dest="json_output")


def add_config_file(command: argparse.ArgumentParser) -> None:
    target = command.add_mutually_exclusive_group()
    target.add_argument("--repo", action="store_const", const="repo", dest="scope",
                        help=f"the repository's own {CONFIG_NAME}, the default")
    target.add_argument("--user", action="store_const", const="user", dest="scope",
                        help=f"~/{CONFIG_NAME}, which applies in every repository")
    target.add_argument("--file", type=Path, help="this configuration file, such as one in a parent directory")
    command.add_argument("--override", type=override_priority, metavar="PRIORITY",
                         help="the key under [override.PRIORITY], which beats every ordinary value; a whole number "
                              "from 1 to 99, where the higher wins")


def override_priority(text: str) -> int:
    if not PRIORITY.fullmatch(text):
        raise argparse.ArgumentTypeError(f"{text!r} is not a priority, a whole number from 1 to 99")
    return int(text)


def seconds(text: str) -> float:
    value = float(text)
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError(f"{text!r} is not a positive number of seconds")
    return value


def add_inbox_parser(subcommands) -> None:
    parser = subcommands.add_parser("inbox", help="put a question, a notice, or a request in the person's inbox, "
                                                   "and answer, discuss, dismiss, snooze, restore, and deliver it")
    commands = parser.add_subparsers(dest="inbox_command", required=True)

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        parsed = commands.add_parser(name, help=help_text)
        parsed.add_argument("--session", help="the asking session's id (default: $PROJECTOR_SESSION)")
        add_output(parsed)
        return parsed

    ask = command("ask", "check, number, and record a question, and print its number, such as 3")
    ask.add_argument("question", help="the question, in one line of at most 120 characters")
    ask.add_argument("--recommend", required=True, help="the answer you recommend, which becomes answer a")
    ask.add_argument("--option", action="append", default=[], help="another answer; repeat for each, up to four")
    detail = ask.add_mutually_exclusive_group()
    detail.add_argument("--detail", default="", help="what the person needs to decide, as Markdown")
    detail.add_argument("--detail-file", type=Path, help="read the detail from this file")
    ask.add_argument("--pr", help="the pull request it is about, as owner/repo#number")
    ask.add_argument("--agent", help="the asking subagent's id, when a subagent asks")
    add_to(ask)

    tell = command("tell", "check, number, and record a notice, and print its number, such as 3")
    tell.add_argument("notice", help="the notice, in one line of at most 120 characters")
    detail = tell.add_mutually_exclusive_group()
    detail.add_argument("--detail", default="", help="the rest of the notice, as Markdown")
    detail.add_argument("--detail-file", type=Path, help="read the detail from this file")
    tell.add_argument("--pr", help="the pull request it is about, as owner/repo#number")
    tell.add_argument("--agent", help="the posting subagent's id, when a subagent posts")
    add_to(tell)

    request = command("request", "check, number, and record a request for work only the person can do, and print "
                                 "its number, such as 3")
    request.add_argument("request", help="the request, in one line of at most 120 characters")
    detail = request.add_mutually_exclusive_group()
    detail.add_argument("--detail", default="", help="the steps the person follows, as Markdown")
    detail.add_argument("--detail-file", type=Path, help="read the steps from this file")
    request.add_argument("--option", action="append", default=[],
                         help="what the person can choose when they finish, each marking the request done; repeat "
                              "for each, up to four")
    request.add_argument("--start", help="what you do once the person presses start, in one line; leave it out when "
                                         "there is nothing to prepare")
    request.add_argument("--pr", help="the pull request it is about, as owner/repo#number")
    request.add_argument("--agent", help="the posting subagent's id, when a subagent posts")
    add_to(request)

    listing = command("list", "list open items: the session's, or every session's without one, then the repository "
                              "inbox's entries")
    listing.add_argument("--all", action="store_true", help="include delivered items")
    listing.add_argument("--repo", action="store_true", help="list only the repository inbox's entries")
    listing.add_argument("--relay", action="store_true",
                         help="list every entry of the relay location's inbox, those a peer scoped to another "
                              "repository too")

    show = command("show", "print one item with its detail and lettered answers, or a repository inbox entry")
    show.add_argument("reference", help="the item's number, such as 3, or an entry's, such as r3")

    answer = command("answer", "record an answer, such as 3.a, or answer a peer's question, such as r3.a")
    answer.add_argument("reference", help="the question's number and the answer's letter, such as 3.a or r3.a")
    answer.add_argument("--text", help="the typed answer, for the question's last letter")
    answer.add_argument("--note", help="more context for the agent, one paragraph of at most 4 KiB")
    add_responder(answer)

    dismiss = command("dismiss", "record that you dismissed a question, read a notice, or declined a request")
    dismiss.add_argument("reference")
    add_responder(dismiss)

    for name, help_text in (("done", "record that you did a request"),
                            ("decline", "record that you declined a request")):
        outcome = command(name, help_text)
        outcome.add_argument("reference", help="the request's number, such as 3, or an entry's, such as r3")
        outcome.add_argument("--text", help="what you tell the agent, in one line")
        outcome.add_argument("--note", help="more context for the agent, one paragraph of at most 4 KiB")
        add_responder(outcome)

    reply = command("reply", "reply with text to an item a peer's agent posted to the repository inbox")
    reply.add_argument("reference", help="the entry's number, such as r3")
    reply.add_argument("--text", required=True, help="the reply, at most 16 KiB; - reads standard input")
    add_responder(reply)

    closing = command("close", "close an item your agent sent a peer, so its replies wake no one, and withdraw it "
                               "from the peer's inbox")
    closing.add_argument("reference", help="the entry's number, such as r3")

    start = command("start", "record that you pressed start on a request, for the start action you read")
    start.add_argument("reference", help="the request's number, such as 3")
    start.add_argument("--action", required=True, help="the start action as you read it, which must match the "
                                                       "request's")

    ready = command("ready", "record that you did a started request's start action")
    ready.add_argument("reference", help="the request's number, such as 3")

    block = command("block", "record why you could not do a started request's start action")
    block.add_argument("reference", help="the request's number, such as 3")
    block.add_argument("--reason", required=True, help="what the person should do before pressing retry, in one "
                                                       "line")

    unclear = command("unclear", "record that you don't understand an open item, as you read it, for its agent to "
                                 "revise")
    unclear.add_argument("reference", help="the item's number, such as 3")
    unclear.add_argument("--subject", help="the item's line as you read it, which must match the item's")
    unclear.add_argument("--detail", help="the item's detail as you read it, which must match the item's")

    discuss = command("discuss", "send the agent your message about an open item, or about a pull request or the "
                                 "session as a message item, whose number it prints")
    discuss.add_argument("reference", nargs="?",
                         help="the item's number, such as 3; leave it out to write about a pull request or the session")
    discuss.add_argument("--text", required=True, help="your message, one paragraph of at most 4 KiB")
    discuss.add_argument("--pr", help="write about this pull request, as owner/repo#number")

    withdraw = command("withdraw", "take back an open item that no longer needs the person, sending the agent nothing")
    withdraw.add_argument("reference")

    revise = command("revise", "replace an open item's text, keeping its number")
    revise.add_argument("reference", help="the item's number, such as 3")
    revise.add_argument("--question", help="the new question, in one line of at most 120 characters")
    revise.add_argument("--request", help="the new request, in one line of at most 120 characters")
    revise.add_argument("--notice", help="the new notice, in one line of at most 120 characters")
    revise.add_argument("--start", help="the request's new start action, in one line; an empty one removes it")
    revise.add_argument("--recommend", help="the new recommended answer, which becomes answer a")
    options = revise.add_mutually_exclusive_group()
    options.add_argument("--option", action="append",
                         help="another answer; repeat for each, up to four, to replace every option but a question's "
                              "answer a, or every option of a request")
    options.add_argument("--no-options", action="store_true",
                         help="drop every option but a question's answer a, or every option of a request")
    detail = revise.add_mutually_exclusive_group()
    detail.add_argument("--detail", help="the new detail, as Markdown; an empty one clears it")
    detail.add_argument("--detail-file", type=Path, help="read the new detail from this file")

    snooze = command("snooze", "hide an open item for a while")
    snooze.add_argument("reference")
    snooze.add_argument("--for", dest="minutes", type=int, default=inbox.SNOOZE_MINUTES, metavar="MINUTES",
                        help="minutes until it returns, at most 1440 (default: 60); 0 wakes it now")

    restore = command("restore", "reopen an item the person dismissed or snoozed, keeping its number")
    restore.add_argument("reference", help="the item's number, such as 3")

    claim = command("claim", "claim a recorded answer for delivery and print its token and text")
    claim.add_argument("reference")
    claim.add_argument("--renew", metavar="TOKEN", help="keep this claim live while its delivery is pending")

    delivered = command("delivered", "mark a claimed answer delivered")
    delivered.add_argument("reference")
    delivered.add_argument("--claim", required=True, metavar="TOKEN", help="the token `claim` printed")
    reopen = command("reopen", "clear a claimed answer whose delivery failed, or publish an item your agent sent a "
                               "peer again, such as r3")
    reopen.add_argument("reference")
    reopen.add_argument("--claim", metavar="TOKEN", help="the token `claim` printed, for a session's own item")
    reopen.add_argument("--text", help="a follow-up for the peer, at most 16 KiB, for an entry such as r3")

    watch = command("watch", "claim, print, and mark delivered each answer, one line an answer")
    watch.add_argument("--interval", type=seconds, default=5.0, help="seconds between passes (default: 5)")
    watch.add_argument("--once", action="store_true", help="make one pass and exit")


def add_to(command: argparse.ArgumentParser) -> None:
    command.add_argument("--to", action="append", default=[], metavar="PEER",
                         help="post it to this peer's inbox in the relay location instead; repeat for each peer")
    command.add_argument("--repo", dest="scope_repo", metavar="OWNER/REPO",
                         help="with --to, show it only in the peer's sessions that work in this repository")


def add_responder(command: argparse.ArgumentParser) -> None:
    """The options of a command that responds to a repository inbox entry, such as r3."""
    command.add_argument("--as", dest="responder", choices=("user", "agent"),
                         help="who responds to a peer's entry: user, from the panel or the console, or agent")
    closes = command.add_mutually_exclusive_group()
    closes.add_argument("--close", dest="close", action="store_const", const=True,
                        help="close the peer's item with this response")
    closes.add_argument("--keep-open", dest="close", action="store_const", const=False,
                        help="keep the peer's item open after this response")


def add_ios_parser(subcommands) -> None:
    parser = subcommands.add_parser("ios", help="build a branch's iOS app in a worktree of its own, put it on a "
                                                 "device, and read the device's crash reports and log")
    commands = parser.add_subparsers(dest="ios_command", required=True)

    # No command takes an abbreviated option, so the ask rule for --allow-untrusted sees every spelling of it.
    def command(name: str, help_text: str, chooses: bool = True) -> argparse.ArgumentParser:
        parsed = commands.add_parser(name, help=help_text, allow_abbrev=False)
        if chooses:
            parsed.add_argument("--app", help="the app, whose scheme is `<app> Development` or `<app>`; "
                                              "the default is ios.app, or the Xcode project's name")
            where = parsed.add_mutually_exclusive_group()
            where.add_argument("--device", metavar="NAME_OR_UDID", help="the paired device to use")
            where.add_argument("--iphone", action="store_const", const="iPhone", dest="kind",
                               help="the one connected iPhone")
            where.add_argument("--ipad", action="store_const", const="iPad", dest="kind",
                               help="the one connected iPad")
            where.add_argument("--mac", action="store_true",
                               help="this Mac, preferring Mac Catalyst when available" if name == "build"
                                    else "this Mac instead of a device")
            if name == "build":
                where.add_argument("--mac-ipad", action="store_true",
                                   help="this Mac, forcing Designed for iPad instead of Mac Catalyst")
        return parsed

    build = command("build", "fetch a branch or a pull request's head, build its app, keep the build, and "
                             "install and open it")
    build.add_argument("target", help="a branch, or a pull request's number")
    build.add_argument("--no-install", action="store_false", dest="install",
                       help="stop after the build, which is for the device a device option names, or any device")
    build.add_argument("--verbose", action="store_true", help="print every line xcodebuild writes")
    build.add_argument("--allow-untrusted", action="store_true",
                       help="build a pull request whose head is not trusted, after you read its build phases "
                            "and scripts")
    install = command("install", "install and open a kept build")
    install.add_argument("target", nargs="?", help="the branch or pull request number it was built from; the "
                                                   "default is the newest kept build")
    add_output(command("devices", "list paired iOS devices and whether each can take an install", chooses=False))
    command("crashes", "copy the app's newest crash reports to ios.output and summarize them")
    logs = command("logs", "write the app's recent log lines to a new file in ios.output")
    logs.add_argument("--last", default="5m", metavar="SPAN", help="how far back to read, such as 20m (default 5m)")
    logs.add_argument("--predicate", help="a log predicate to use instead of the app's subsystem and faults")
    command("cleanup", "remove the worktree, DerivedData, and every kept build", chooses=False)


def ios_output(config: Config, checkout: Path) -> Path:
    """Where `project ios crashes` and `logs` write: `ios.output`, or `~/Desktop`. Only `~/.projector.toml`, which
    you wrote yourself, may send them outside the checkout and Projector's state directory.

    A relative value is resolved against the checkout here, and that absolute path is both the one checked and the
    one returned, so the writer never resolves it again against the command's working directory."""

    output = checkout / Path(config.setting("ios.output") or "~/Desktop").expanduser()
    if config.setting("ios.output") is not None and not config.from_user("ios.output"):
        config.confine("ios.output", output, (checkout, state_home()))
    return output


def run_ios(arguments: argparse.Namespace) -> int:
    command = arguments.ios_command
    if command == "devices":
        found = ios.devices()
        if arguments.json_output:
            print(json_text({"devices": [device.as_json() for device in found]}))
            return 0
        if not found:
            print("No paired iOS devices.")
        for device in found:
            reach = "" if device.installable else ", can't take an install"
            print(f"{device.name}  {device.kind}  {device.udid}  {device.tunnel}{reach}")
        return 0
    checkout = discover_git_root(Path.cwd())
    if command == "cleanup":
        ios.clean(checkout)
        return 0
    config = load_config(checkout)
    app = arguments.app or config.setting("ios.app")
    where = {"app": app, "wanted": arguments.device, "kind": arguments.kind,
             "mac": arguments.mac or getattr(arguments, "mac_ipad", False)}
    output = ios_output(config, checkout)
    if command == "build":
        ios.build(checkout, arguments.target, project_setting=config.setting("ios.project"), install=arguments.install,
                  verbose=arguments.verbose, allow_untrusted=arguments.allow_untrusted,
                  mac_ipad=arguments.mac_ipad, **where)
    elif command == "install":
        ios.install(checkout, arguments.target, **where)
    elif command == "crashes":
        ios.crash_reports(checkout, output=output, **where)
    else:
        ios.device_log(checkout, output=output, span=arguments.last, predicate=arguments.predicate, **where)
    return 0


class NoWorktree(ProjectorError):
    exit_code = 66


def run_worktree(arguments: argparse.Namespace) -> int:
    """Print the folder of the worktree that has the branch checked out, or the pull request's branch."""
    checkout = discover_git_root(Path.cwd())
    if ios.NUMBER.fullmatch(arguments.target):
        branch = review.read_pull_request(review.origin_repo(checkout), int(arguments.target))["head"]["ref"]
        named = f"pull request {arguments.target}'s branch {branch}"
    else:
        branch = arguments.target
        named = f"branch {branch}"
    found = review.worktree_on_branch(checkout, branch)
    if found is None:
        raise NoWorktree(f"no worktree has {named} checked out")
    print(found)
    return 0


class NoPreview(ProjectorError):
    exit_code = 66


def run_preview(arguments: argparse.Namespace) -> int:
    """Print the pull request's Vercel preview, from the watch daemon's last result for it when it has one."""
    repo, number = watch.parse_target(arguments.target)
    if number is None:
        raise UsageError(f"{arguments.target!r} names a repository; name one of its pull requests")
    url = rows.pull_preview(watch.state_root(), repo, number)
    if url is None:
        raise NoPreview(f"{repo}#{number} has no Vercel preview")
    print(url)
    return 0


def add_watch_parser(subcommands) -> None:
    parser = subcommands.add_parser("watch", help="subscribe the session to the pull requests it fixes and reviews, "
                                                   "and deliver what the watch daemon finds on them")
    commands = parser.add_subparsers(dest="watch_command", required=True)

    def command(name: str, help_text: str, session: bool = True) -> argparse.ArgumentParser:
        parsed = commands.add_parser(name, help=help_text)
        if session:
            parsed.add_argument("--session", help="the session's id (default: $PROJECTOR_SESSION, then "
                                                  "$CLAUDE_CODE_SESSION_ID)")
        return parsed

    def roles(parsed: argparse.ArgumentParser) -> None:
        parsed.add_argument("--role", choices=("fix", "review"), default="fix", help="the role (default: fix)")
        parsed.add_argument("--model", help="for review, the model ID the session reviews with")

    add = command("add", "subscribe the session to fix or review a pull request, or to review a repository's")
    add.add_argument("target", nargs="?", help="owner/repo#number, a pull request URL, or, for review, owner/repo")
    add.add_argument("--from-output", metavar="FILE",
                     help="subscribe to fix each open pull request that a command's output shows it opened or pushed "
                          "to, in the checkout's origin or a repository the output pushed to; - reads standard input")
    roles(add)
    add.add_argument("--reviewer", help="for review, the login the reviews post as (default: review.username, then "
                                        "the account gh is signed in as)")
    add_output(add)
    for name, help_text in (("remove", "end the session's subscription, and leave its exclusions"),
                            ("drop", "keep the pull request out of the role for this session"),
                            ("restore", "let a dropped pull request back into the role for this session")):
        changed = command(name, help_text)
        changed.add_argument("target", help="owner/repo#number or a pull request URL, or owner/repo for remove "
                                            "--role review")
        roles(changed)
        add_output(changed)
    add_output(command("list", "list subscriptions, whether each session is live, and which roles it owns: the "
                               "session's, or every session's without one"))
    add_output(command("take", "print and clear the session's events, and renew the session"))
    renew = command("renew", "mark the session live")
    renew.add_argument("--deliverer", required=True, choices=watch.DELIVERERS,
                       help="what delivers the session's events: Projector's mod, or `project watch stream`")
    command("stream", "renew the session and print each event as it arrives, until stopped")
    command("codex-hook", "handle a Codex lifecycle hook from standard input", session=False)
    command("codex-retry", "resend a pending Codex batch; it can duplicate an accepted message")
    command("disconnect", "disconnect session delivery while keeping pending work")
    add_output(command("status", "report the watch daemon, its live sessions and targets, its last pass, and the "
                                 "GraphQL points it spent in the last hour", session=False))
    command("serve", "run the watch daemon; every other watch command starts it", session=False)
    command("stop", "ask the watch daemon to exit", session=False)


REMOVED_KEY_COMMANDS = ("export", "import")
JOIN_TIMEOUT = 30 * 60.0
# A line `key grant` prints is 318 characters, so a longer paste is something else.
MAX_PASTE = 4096
STORED_NOTHING = "nothing was stored"


def add_agent_parser(subcommands) -> None:
    parser = subcommands.add_parser("agent", help="register the session under a name and a summary, list your "
                                                   "registered sessions, and message them")
    commands = parser.add_subparsers(dest="agent_command", required=True)

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        parsed = commands.add_parser(name, help=help_text)
        parsed.add_argument("--session", help="the session's id (default: $PROJECTOR_SESSION, then "
                                              "$CLAUDE_CODE_SESSION_ID)")
        add_output(parsed)
        return parsed

    register = command("register", "record the session's name, summary, and model, so your other sessions can "
                                   "find and message it")
    register.add_argument("--name", help="1 to 32 letters, digits, and hyphens, unique among your live sessions")
    register.add_argument("--summary", help=f"what the session is doing, one line of at most {agents.MAX_SUMMARY} "
                                            "characters")
    register.add_argument("--model", help="the model ID the session runs")
    command("unregister", "stop the session being reachable: remove its registration, delete its relay refs, and "
                          "keep subscribing from registering it until it registers again")
    listed = command("list", "list your live registered sessions")
    listed.add_argument("--all", action="store_true", dest="everyone", help="list lapsed sessions too")
    send = command("send", "send a message to another of your registered sessions")
    send.add_argument("to", help="the session's name, its full session ID, or the short ID list shows")
    send.add_argument("text", help="the message, at most 16 KiB; - reads standard input")
    reply = command("reply", "answer a message, to the session that sent it")
    reply.add_argument("id", help="the message's ID, m- and 32 hex digits")
    reply.add_argument("text", help="the reply, at most 16 KiB; - reads standard input")
    read = command("read", "print a message sent to this session, with who sent it")
    read.add_argument("id", help="the message's ID, m- and 32 hex digits")

    key = commands.add_parser("key", help="make, show, copy, and remove the key that lets the relay carry "
                                          "messages between your machines")
    keys = key.add_subparsers(dest="key_command", required=True, metavar="{init,show,join,grant,remove}")
    init = keys.add_parser("init", help="make the relay's key and store it in the OS keychain, or inline in "
                                        f"~/{CONFIG_NAME} with --inline")
    init.add_argument("--inline", action="store_true", help=f"store the key inline in ~/{CONFIG_NAME}")
    add_output(init)
    add_output(keys.add_parser("show", help="print the key's ID, its public key, and where it is stored"))
    join = keys.add_parser("join", help="copy the key from another of your machines, which runs the command this "
                                        "prints; terminal only")
    join.add_argument("--inline", action="store_true", help=f"store the key inline in ~/{CONFIG_NAME}")
    join.add_argument("--replace", action="store_true", help="replace the key this machine holds")
    grant = keys.add_parser("grant", help="encrypt this machine's key to a request `key join` printed on another "
                                          "machine; terminal only")
    grant.add_argument("request", help="the pj1- request `key join` printed")
    keys.add_parser("remove", help="delete agent.key and its keychain item, which turns the relay off here")
    for removed in REMOVED_KEY_COMMANDS:
        # No help, so help lists none of them; a prefix no argument starts with takes any arguments they had.
        keys.add_parser(removed, add_help=False, prefix_chars="\0").add_argument("ignored", nargs="*")

    peer = commands.add_parser("peer", help="list another person's public key under a name, so their agents can "
                                            "reach your inbox and yours theirs")
    peers = peer.add_subparsers(dest="peer_command", required=True)
    added = peers.add_parser("add", help="list a person's public key under a name you choose; terminal only")
    added.add_argument("name", help="your name for them, 1 to 32 letters, digits, and hyphens")
    added.add_argument("public_key", help="the public key their `project agent key show` prints")
    added.add_argument("--replace", action="store_true", help="give a name you already listed this key instead")
    removed_peer = peers.add_parser("remove", help="stop a person's agents reaching your inbox")
    removed_peer.add_argument("name", help="the name you listed them under")
    add_output(peers.add_parser("list", help="list your peers, with each one's key ID"))

    relayed = commands.add_parser("relay", help="show the relay location agent.relay gives this directory")
    relays = relayed.add_subparsers(dest="relay_command", required=True)
    add_output(relays.add_parser("show", help="print the relay location this directory resolves to, the file that "
                                              "set it, whether it waits for `project config allow`, and its last "
                                              "state"))


def add_hosted_parser(subcommands) -> None:
    parser = subcommands.add_parser("hosted", help="sign in to the hosted Projector service hosted.url names, show "
                                                   "the account, subscribe, claim an installation, relay through "
                                                   "the service, and sign out")
    commands = parser.add_subparsers(dest="hosted_command", required=True)
    commands.add_parser("login", help="sign in through GitHub, keep the account token in the OS keychain, "
                                      "register agent.key's public key, and point the relay at the hosted relay "
                                      "unless ~/.projector.toml names another or the service gives no keys for it")
    commands.add_parser("relay", help="point the relay at the hosted relay in ~/.projector.toml and write its AWS "
                                      "profile, replacing the relay that file names")
    commands.add_parser("credentials", help="print short-lived keys for the hosted relay, as the JSON an AWS "
                                            "credential_process prints")
    add_output(commands.add_parser("status", help="print the account's login, plan, subscription, paid seats, and "
                                                  "registered keys"))
    subscribing = commands.add_parser("subscribe", help="open the page that subscribes the account to a plan")
    subscribing.add_argument("plan", help="the plan, as the service names it")
    subscribing.add_argument("--seats", type=positive, help=f"the seats to buy, which the {hosted.TEAM} plan needs")
    subscribing.add_argument("--no-browser", action="store_false", dest="browser",
                             help="print the page's address instead of opening it")
    claiming = commands.add_parser("claim", help="pay for the hosted service app's installation on an account or "
                                                 "organization you administer, which has no payer yet")
    claiming.add_argument("owner", help="the account or organization the app is installed on")
    commands.add_parser("logout", help="revoke the account token, remove it from the keychain, and remove the "
                                       "hosted relay's settings where they are still the hosted relay's")


def positive(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number of at least 1")
    return int(text)


def run_hosted(arguments: argparse.Namespace) -> int:
    start = config_start(argparse.Namespace(root=None))
    config = load_config(start)
    url = hosted.address(config)
    command = arguments.hosted_command
    if command == "login":
        settings = hosted.relay_settings(config)
        key, why = relay.command_key()
        hosted.login(url, key, why, print, settings, start)
    elif command == "relay":
        print(hosted.use_relay(url, hosted.relay_settings(config), start, switch=True))
    elif command == "credentials":
        sys.stdout.write(hosted.credentials(url))
    elif command == "status":
        found = hosted.account(url)
        if arguments.json_output:
            print(json_text({"url": url, **found}))
        else:
            print("\n".join(hosted.status_lines(url, found)))
    elif command == "subscribe":
        print(hosted.subscribe(url, arguments.plan, arguments.seats, arguments.browser))
    elif command == "claim":
        print(hosted.claim(url, arguments.owner))
    else:
        print(hosted.logout(url, hosted.relay_settings(config)))
    return 0


def terminal_line(prompt: str, deadline: float, outcome: str) -> str:
    """A line typed at the terminal by `deadline`, of at most `MAX_PASTE` bytes, or an error that ends with
    `outcome`, such as "nothing was stored". A thread reads standard input's file descriptor a byte at a time, so a
    read that never returns cannot hold the process, and no byte after the line is consumed."""
    stream = sys.stdin.fileno()
    lines: queue.Queue = queue.Queue()

    def read() -> None:
        data = bytearray()
        try:
            while len(data) <= MAX_PASTE and (byte := os.read(stream, 1)) not in (b"", b"\n"):
                data += byte
        except OSError:
            pass
        lines.put(bytes(data))

    with interruptible_waits() as wait:
        print(prompt, end="", flush=True)
        threading.Thread(target=read, name="terminal", daemon=True).start()
        try:
            data = wait(lines, deadline)
        except queue.Empty:
            raise relay.RelayError(f"nothing was entered within {JOIN_TIMEOUT / 60:g} minutes, so {outcome}") from None
    if len(data) > MAX_PASTE:
        raise relay.RelayError(f"the line is longer than {MAX_PASTE} bytes, so {outcome}")
    return data.decode("utf-8", "replace").strip()


def confirmed(prompt: str, deadline: float, outcome: str) -> bool:
    return terminal_line(prompt, deadline, outcome).lower() in ("y", "yes")


def join_key(root: Path, arguments: argparse.Namespace) -> tuple[relay.Key, str, str]:
    """Make a request for the relay key, read the line `key grant` prints for it, and store the key it carries.
    The temporary private key lives only in this function."""
    relay.check_join(inline=arguments.inline, replace=arguments.replace)
    deadline = time.monotonic() + JOIN_TIMEOUT
    private = crypto.new_private_key()
    request = relay.make_request(private, socket.gethostname())
    print(f"On a machine that has the relay key, run this in a terminal:\n\n  project agent key grant {request}\n\n"
          f"Request fingerprint: {relay.fingerprint(crypto.public_key(private))}")
    key = relay.accept_line(private, terminal_line("Paste the line it prints here: ", deadline, STORED_NOTHING))
    key_id = crypto.key_id(crypto.public_key(key))
    if not confirmed(f"Key {key_id}. Does the other machine show the same key? [y/N] ", deadline,
                     STORED_NOTHING):
        raise relay.RelayError(f"key {key_id} was not confirmed, so {STORED_NOTHING}")
    return relay.join_key(root, key, inline=arguments.inline, replace=arguments.replace)


def grant_key(request: str) -> int:
    label, public = relay.parse_request(request)
    value = relay.configured()
    if not value:
        raise relay.RelayError("this machine holds no relay key to grant; run `project agent key grant` on a "
                               "machine whose `project agent key show` prints one")
    print(f"Request from {label}, fingerprint {relay.fingerprint(public)}.")
    outcome = "nothing was encrypted"
    if not confirmed(f"Encrypt key {relay.value_id(value)} to it? [y/N] ", time.monotonic() + JOIN_TIMEOUT, outcome):
        raise relay.RelayError(f"not confirmed, so {outcome}")
    key = relay.read_key(value)
    print(f"Paste this line into the waiting `project agent key join`:\n\n  {relay.grant_line(key, public)}\n\n"
          f"Key {key.id}")
    return 0


def run_agent_key(arguments: argparse.Namespace) -> int:
    root = watch.state_root()
    command = arguments.key_command
    if command in REMOVED_KEY_COMMANDS:
        raise UsageError(f"`project agent key {command}` is gone, because the key it copied showed on the screen; "
                         "run `project agent key join` in a terminal on the machine that needs the key")
    if command in ("join", "grant") and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise EnvironmentError(f"`project agent key {command}` handles the key, so it runs only with a terminal on "
                               "standard input and output, where no agent can run it; run "
                               f"`project agent key {command}` yourself in a terminal")
    if command == "grant":
        return grant_key(arguments.request)
    if command == "show":
        shown = relay.show_key()
        if arguments.json_output:
            print(json_text(shown))
        else:
            print(f"key {shown['key_id']}\npublic key: {shown['public_key']}\nstored: {shown['store']}\n"
                  f"{relay.SHARE}")
        return 0
    if command == "remove":
        removed, found = relay.remove_key(root)
        watch.ensure_daemon(root, distribution_version(), newer_release)
        print(f"removed key {removed} from {user_config_path()}; {found}. The relay is off on this machine, and "
              "the watch daemon deletes this machine's agents' refs on its next pass")
        return 0
    path = user_config_path()
    if command == "join":
        try:
            key, store, reason = join_key(root, arguments)
        except KeyboardInterrupt:
            print(f"\nproject: stopped, so {STORED_NOTHING}", file=sys.stderr)
            return 130
    else:
        key, store, reason = relay.init_key(root, inline=arguments.inline)
    queued = agents.publish_waiting(root, key, time.time())
    if queued:
        watch.ensure_daemon(root, distribution_version(), newer_release)
    if command == "init" and arguments.json_output:
        print(json_text({"key_id": key.id, "store": store, "reason": reason, "file": str(path),
                         "queued": queued}))
        return 0
    where = (f"stored inline in {path}, mode 0600, because {reason}" if store == "inline"
             else f"stored in the {store}; {path} names it as agent.key = \"keychain:{key.id}\"")
    print(f"key {key.id} {where}")
    if queued:
        print(f"queued the presence of {len(queued)} registered session{'' if len(queued) == 1 else 's'} for the "
              "relay; the watch daemon pushes it within seconds")
    print(relay.COPY)
    return 0


def run_agent_peer(arguments: argparse.Namespace) -> int:
    command = arguments.peer_command
    if command == "list":
        rows, unknown = relay.peer_rows(watch.state_root())
        if arguments.json_output:
            print(json_text({"peers": rows, "unknown": unknown}))
            return 0
        for row in rows:
            opened = row["last_opened"]
            when = watch.stamp(opened / 1000) if isinstance(opened, int) else "nothing opened yet"
            print(f"{row['name']}\tkey {row['key_id']}\t{when}")
        if not rows:
            print("no peers; run `project agent peer add <name> <public-key>` in a terminal to add one")
        for sender in unknown:
            print(f"unknown key {sender['key_id']} sealed a record to you in {sender['repo']} at {sender['at']}; if "
                  f"you know whose it is, run `project agent peer add <name> {sender['public_key']}` in a terminal")
        return 0
    if command == "remove":
        key_id = relay.remove_peer(arguments.name)
        print(f"removed peer {arguments.name.lower()}, key {key_id}, from {user_config_path()}; their agents can no "
              "longer reach your inbox")
        return 0
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise EnvironmentError("`project agent peer add` decides who can post to your inbox, so it runs only with a "
                               "terminal on standard input and output, where no agent can run it; run it yourself in "
                               "a terminal")
    name, public = relay.check_peer(arguments.name, arguments.public_key, replace=arguments.replace)
    key_id = crypto.key_id(public)
    outcome = "no peer was added"
    if not confirmed(f"Does {name}'s project agent key show print key {key_id}? [y/N] ",
                     time.monotonic() + JOIN_TIMEOUT, outcome):
        raise relay.RelayError(f"key {key_id} was not confirmed, so {outcome}")
    relay.add_peer(name, public, replace=arguments.replace)
    print(f"added peer {name}, key {key_id}, to {user_config_path()}. Their agents reach your inbox once {name} lists "
          "your public key too, which `project agent key show` prints")
    return 0


def warn_ignored(config: Config) -> None:
    for source, key in config.ignored:
        where = "from" if source.override is None else "outside an override in"
        print(f"project: {source} sets {key}, which Projector reads only {where} {user_config_path()}; ignoring it",
              file=sys.stderr)


def run_agent(arguments: argparse.Namespace) -> int:
    if arguments.agent_command == "key":
        return run_agent_key(arguments)
    if arguments.agent_command == "peer":
        return run_agent_peer(arguments)
    if arguments.agent_command == "relay":
        return show_relay(arguments)
    root = watch.state_root()
    command = arguments.agent_command
    now = time.time()
    session = watch.session_id(arguments.session, required=command != "list")
    here = here_config()
    warn_ignored(here)
    if command == "list":
        rows = agents.listing(root, session, now, everyone=arguments.everyone)
        caller = agents.record(root, session) if session else None
        if caller:
            repo, location = caller.get("repo"), caller.get("location") or caller.get("repo")
            waits = agents.waiting_text(location, caller.get("location_source") or "", caller.get("allow") or ()) \
                if caller.get("relay") == "waiting" else ""
        else:
            repo = agents.checkout(Path.cwd()).get("repo")
            relaying = agents.relay_place(Path.cwd(), repo)
            location, waits = relaying.location, relaying.waits
        running, line = relay.header(root, location, repo, waits)
        if arguments.json_output:
            print(json_text({"local_only": not running, "relay": line, "agents": rows}))
            return 0
        print(line)
        for row in rows:
            print(agents.row_text(row, now))
        if not rows:
            print("no registered session" if arguments.everyone else "no live registered session")
        return 0
    if command == "read":
        message, sender = agents.read(root, session, arguments.id, now)
        if arguments.json_output:
            reader = (agents.record(root, session) or {}).get("repo")
            print(json_text({"message": message, "sender": sender, "notice": agents.NOTICE,
                             "crosses": agents.crosses(message, reader),
                             "private_notice": agents.private_notice(message, reader) or None}))
        else:
            print(agents.read_text(message, sender, (agents.record(root, session) or {}).get("repo")))
        return 0
    ensure = lambda: watch.ensure_daemon(root, distribution_version(), newer_release)
    if command == "register":
        found, off = agents.register(root, session, name=arguments.name, summary=arguments.summary,
                                     model=arguments.model, cwd=Path.cwd(), now=now)
        ensure()
        way = watch.delivery(root, session, now)
        if arguments.json_output:
            print(json_text({"session": session, "agent": found, "delivery": way, "relay": found["relay"],
                             "relay_off": off}))
        else:
            place = " ".join(part for part in (found.get("repo"), found.get("branch")) if part) or found["cwd"]
            relayed = ("queued for the relay" + (f" through {found['location']}" if found.get("location")
                                                  and found["location"] != found.get("repo") else "")
                       if found["relay"] == "pending" else f"local only: {off}")
            print(f"registered {agents.label(found, session)} ({agents.describe(found['host'], found.get('model'))}) "
                  f"in {place}; delivery: {way}; {relayed}")
        return 0
    if command == "unregister":
        found, queued = agents.unregister(root, session, now)
        if queued:
            ensure()
        if arguments.json_output:
            print(json_text({"session": session, "registered": found is not None,
                             "name": found.get("name") if found else None, "relay_refs_queued": queued}))
        elif found is None:
            print("this session is not registered; subscribing will not register it")
        else:
            refs = f"{queued} ref{'' if queued == 1 else 's'} queued for deletion" if queued else "no refs to delete"
            print(f"unregistered {agents.label(found, session)}; relay: {refs}")
        return 0
    text = sys.stdin.read().rstrip("\n") if arguments.text == "-" else arguments.text
    limit = agents.message_limit(here)
    if command == "send":
        message, found, way = agents.send(root, session, arguments.to, text, now, limit=limit)
    else:
        message, found, way = agents.reply(root, session, arguments.id, text, now, limit=limit)
    ensure()
    public = (way.startswith("relay") and not is_s3(found["location"])
              and relay.visibility(root, found["location"]) != "PRIVATE")
    if arguments.json_output:
        print(json_text({"message": message, "to": found, "delivery": way,
                         **({"reminder": relay.PUBLIC_REMINDER} if public else {})}))
    else:
        print(agents.summary_of(message, found, way))
        if public:
            print(relay.PUBLIC_REMINDER)
    return 0


def show_relay(arguments: argparse.Namespace) -> int:
    """`project agent relay show`: the relay location the current directory resolves to, the file that set it,
    whether it waits for `project config allow`, and what the location's last job found."""
    root = watch.state_root()
    repo = agents.checkout(Path.cwd()).get("repo")
    relaying = agents.relay_place(Path.cwd(), repo)
    location, source, waits = relaying.location, relaying.source, relaying.waits
    found = (watch.status(root, time.time())["relay"]["repositories"] or {}).get((location or "").lower()) or {}
    cache = relay.read_cache(root, location) if location else {}
    refused = relay.location_refusal(root, location, repo) if location else ""
    report = {"location": location, "repo": repo, "source": source if location else None, "waiting": bool(waits),
              "allow": agents.allow_commands(location, relaying.allow) if waits and location else [],
              "state": found.get("state"), "polled_at": cache.get("polled_at"),
              "visibility": cache.get("visibility"), "permission": cache.get("permission"), "refused": refused,
              "error": found.get("error") or ""}
    if relaying.s3:
        report.update(s3=relaying.s3, region=found.get("region"), credentials=found.get("source"),
                      probe=cache.get("probe"), visibility=None)
    if arguments.json_output:
        print(json_text(report))
        return 0
    if not location:
        print(f"location: none; {relay.NO_ORIGIN}, and no agent.relay names one")
        return 0
    print(f"location: {location}" + ("" if location == repo else f", for work in {repo or 'this checkout'}"))
    print(f"set by: {source}")
    if waits:
        print(f"waits for: {' and '.join(f'`{command}`' for command in report['allow'])}, run in a terminal")
    if relaying.s3:
        probe = report["probe"] or {}
        print(f"region: {report['region'] or relaying.s3.get('region') or 'not read yet'}; credentials: "
              f"{report['credentials'] or 'not read yet'}; probe: "
              + ("passed" if probe.get("result") == "ok" else probe.get("result") or "not run yet")
              + (f", {probe['at']}" if probe.get("at") else ""))
        if found.get("refreshable") is False:
            print("note: session credentials in the environment cannot be refreshed; set agent.s3_profile to a "
                  "profile with a credential_process instead")
    state = report["state"] or "not run yet"
    print(f"state: {state}" + (f", polled {report['polled_at']}" if report["polled_at"] else "")
          + (f", {report['visibility']}" if report["visibility"] not in (None, "unknown") else "")
          + (f", permission {report['permission']}" if report["permission"] else ""))
    for problem in (refused, report["error"]):
        if problem and problem != state:
            print(f"off: {problem}" if problem == refused else f"error: {problem}")
    return 0


def here_config():
    return load_config(config_start(argparse.Namespace(root=None)))


def watch_reviewer(explicit: Optional[str]) -> str:
    configured = here_config().setting("review.username")
    operator = "" if explicit or configured else review.authenticated_login()
    reviewer = review.reviewer_login(explicit, configured, operator)
    if not re.fullmatch(r"[A-Za-z0-9-]+", reviewer):
        raise UsageError(f"{reviewer!r} is not a GitHub login")
    return reviewer


def watch_subscription(arguments: argparse.Namespace, repo: str, number: Optional[int]) -> watch.Subscription:
    if arguments.role == "fix":
        if number is None:
            raise UsageError(f"{repo} is a repository; a session fixes a pull request, as owner/repo#number")
        if arguments.model or arguments.reviewer:
            raise UsageError("--model and --reviewer go with --role review")
        return watch.Subscription(repo, number, "fix")
    if not arguments.model:
        raise UsageError("--role review needs --model, the model ID the session reviews with")
    review.model_key(arguments.model)
    return watch.Subscription(repo, number, "review", arguments.model, watch_reviewer(arguments.reviewer))


def codex_hook_problem(root: Path, session: str, way: str) -> Optional[str]:
    """Why Codex runs no Projector hooks for this session, or None. A Codex session whose hooks never ran
    has no registration, so it is known by the `CODEX_SESSION_ID` Codex sets for the commands it runs."""
    if way not in ("codex", "none"):
        return None
    record = codex_watch.registration(watch.session_folder(root, session))
    if record.get("executable") and record.get("cwd"):
        return codex_watch.hook_problem(record["executable"], record["cwd"])
    if os.environ.get("CODEX_SESSION_ID") == session and (executable := shutil.which("codex")):
        return codex_watch.hook_problem(executable, os.getcwd())
    return None


def watch_delivery(root: Path, session: str) -> tuple[str, str, Optional[str]]:
    way = watch.delivery(root, session, time.time())
    problem = codex_hook_problem(root, session, way)
    if way != "none":
        return way, f"events: {way}" + (f" — but {problem}" if problem else ""), problem
    advice = f"start `project watch stream --session {session}` under your host's monitor facility"
    return way, "events: none — " + (f"{problem}; until then, {advice}" if problem else advice), problem


def report_added(root: Path, session: str, added: list[str], json_output: bool, unchanged: str) -> None:
    way, line, problem = watch_delivery(root, session)
    if json_output:
        print(json_text({"added": added, "delivery": way, "codex_hooks": problem}))
        return
    for written in added:
        print(f"added {written}")
    if not added:
        print(unchanged)
    print(line)


def run_watch(arguments: argparse.Namespace) -> int:
    root = watch.state_root()
    command = arguments.watch_command
    version = distribution_version()
    json_output = getattr(arguments, "json_output", False)
    ensure = lambda: watch.ensure_daemon(root, version, newer_release)
    if command == "codex-hook":
        try:
            event = json.load(sys.stdin)
            if not isinstance(event, dict):
                raise UsageError("Codex hook input must be a JSON object")
            result = codex_watch.hook(root, event, time.time(), ensure)
        except (ValueError, OSError, subprocess.SubprocessError, ProjectorError) as error:
            result = {"systemMessage": "Projector: automatic Codex delivery unavailable; "
                      "inspect watch status or use the stream fallback. " + str(error)[:200]}
        # Hook stdout uses Codex's schema rather than Projector's CLI envelope.
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if command in ("disconnect", "codex-retry"):
        session = watch.session_id(arguments.session)
        folder = watch.session_folder(root, session)
        if command == "disconnect":
            codex_watch.disconnect(folder)
            print(f"disconnected {session}; subscriptions and pending events remain")
        else:
            codex_watch.retry(folder, time.time())
            ensure()
            print(f"retrying {session}'s pending batch; this can duplicate an accepted message")
        return 0
    if command == "serve":
        return watch.serve(root, version)
    if command == "stop":
        pid = watch.stop_daemon(root)
        print(f"stopped the watch daemon {pid}" if pid else "no watch daemon is running")
        return 0
    started = watch.ensure_daemon(root, version, newer_release)
    if command == "status":
        report = {"daemon": started, **watch.status(root, time.time())}
        registered = [record for name in report["deliveries"]
                      if (record := codex_watch.registration(watch.session_folder(root, name))).get("executable")]
        report["codex_hooks"] = (codex_watch.hook_problem(registered[-1]["executable"], registered[-1]["cwd"])
                                 if registered else None)
        if json_output:
            print(json_text(report))
        else:
            state = "starting" if started != "running" else (
                f"running, pid {report['pid']}, version {report['version']}, started {report['started_at']}, "
                f"operator {report['operator'] or 'unknown'}")
            print(f"daemon: {state}")
            print(f"live sessions: {', '.join(report['live_sessions']) or 'none'}")
            print(f"targets: {', '.join(report['targets']) or 'none'}")
            print(f"repositories: {', '.join(report['repositories']) or 'none'}")
            print(f"last pass: {report['last_pass'] or 'none yet'}")
            print(f"GraphQL points in the last hour: {report['graphql_points_last_hour']}")
            key = report["relay"]["key"]
            peers = report["relay"].get("peers") or {}
            count = peers.get("count") or 0
            listed = (f", {count} peer{'' if count == 1 else 's'}" if count else "") + \
                (f" (agent.peers: {peers['error']})" if peers.get("error") else "")
            print(f"relay: on, key {key['id']} ({key['store']}){listed}" if key["state"] == "on" else
                  f"relay: reading key {key['id']}" if key["state"] == "reading" else
                  f"relay: off ({key['error'] or 'no agent.key'})")
            for waiting in report["relay"].get("waiting") or []:
                commands = " and ".join(f"`{command}`" for command in waiting.get("allow")
                                        or agents.allow_commands(waiting["location"]))
                print(f"relay {waiting['location']}: waiting, set by {waiting['source']}; run {commands} in a "
                      "terminal to relay through it")
            for repo, found in report["relay"]["repositories"].items():
                problems = "; ".join(part for part in (found.get("error"), *found.get("errors", [])) if part)
                if found.get("refused") and found.get("refused") != found.get("error"):
                    problems = "; ".join(part for part in (f"off for the sessions agent.relay sends here: "
                                                           f"{found['refused']}", problems) if part)
                latest = (found.get("rejections") or [None])[-1]
                why = (f" (latest: {relay.REASONS.get(latest['reason'], latest['reason'])}, {latest['at'][11:16]})"
                       if latest else "")
                unknown = f", unknown senders: {', '.join(found['senders'])}" if found.get("senders") else ""
                seen = ", ".join(part.lower() for part in (found.get("visibility"), found.get("permission"))
                                 if part and part != "unknown")
                if found.get("source"):
                    probe = (found.get("probe") or {}).get("result")
                    checked = "probe passed" if probe == "ok" else "probe not run" if not probe else "probe off"
                    seen = ", ".join([found.get("region") or "", f"credentials from {found['source']}", checked])
                print(f"relay {repo}: {found.get('state')}" + (f" ({seen})" if seen else "")
                      + (", bare clone" if found.get("clone") else "")
                      + f", {found.get('queued', 0)} queued, {found.get('rejected', 0)} rejected{why}{unknown}"
                      + (f"; {problems}" if problems else ""))
            for checkout, found in report["default_branches"].items():
                print(f"default branch {checkout}: {found.get('state')} at {found.get('at')}"
                      + (f"; {found['error']}" if found.get("error") else ""))
            if report["codex_hooks"]:
                print(f"codex hooks: {report['codex_hooks']}")
            for session, found in report["deliveries"].items():
                expires = found["expires_at"]
                when = watch.stamp(expires) if isinstance(expires, (int, float)) else "unknown"
                unloaded = ", unloaded by Codex until the next batch" if found["unloaded_at"] else ""
                print(f"delivery {session}: {found['state']}{unloaded}, expires {when}, "
                      f"batch {found['batch_id'] or 'none'} {found['last_error']}")
                if notice := found.get("notice"):
                    print(f"  queue notice: {notice['state']}")
        return 0
    session = watch.session_id(arguments.session, required=command != "list")
    if command == "list":
        rows = watch.listing(root, session)
        if json_output:
            print(json_text({"subscriptions": rows}))
        for row in [] if json_output else rows:
            if row["excluded"]:
                owns = "excluded"
            elif "owner" in row:
                owns = "owner" if row["owner"] else "not owner"
            else:
                owns = f"owns {', '.join(f'#{number}' for number in row['owns'])}" if row["owns"] else "owns none"
            columns = [row["line"], "live" if row["live"] else "lapsed", owns]
            print("\t".join(columns if session else [row["session"], *columns]))
    elif command == "add":
        if (arguments.target is None) == (arguments.from_output is None):
            raise UsageError("`project watch add` takes a target or --from-output, and not both")
        if arguments.from_output is not None:
            text = (sys.stdin.read() if arguments.from_output == "-"
                    else Path(arguments.from_output).read_text(encoding="utf-8", errors="replace"))
            here = here_config()
            if here.setting("watch.auto_start") is False:
                report_added(root, session, [], json_output,
                             "watch.auto_start is false, so the output subscribes the session to nothing")
                return 0
            added, problems, subscribed = watch.add_from_output(root, session, text, Path.cwd())
            if subscribed:
                agents.register_subscriber(root, session, Path.cwd(), time.time(), here)
            for problem in problems:
                print(f"project: {problem}", file=sys.stderr)
            report_added(root, session, added, json_output, "the output shows no new pull request to fix")
            return 0
        repo, number = watch.parse_target(arguments.target)
        wanted = watch_subscription(arguments, repo, number)
        line = watch.add(root, session, wanted)
        if number is not None:
            watch.request_refresh(root, [(repo, number)])
        agents.register_subscriber(root, session, Path.cwd(), time.time(), here_config())
        report_added(root, session, [line] if line else [], json_output,
                     f"the session already subscribes to {wanted.target} {wanted.role}")
    elif command in ("remove", "drop", "restore"):
        repo, number = watch.parse_target(arguments.target)
        if number is None and (command != "remove" or arguments.role == "fix"):
            raise UsageError(f"{repo} is a repository; name a pull request, as owner/repo#number")
        if arguments.model:
            review.model_key(arguments.model)
        if command == "drop":
            reviewer = None
            if arguments.role == "review" and arguments.model:
                covering = watch.reviewed_models(watch.subscriptions(watch.session_folder(root, session)), repo,
                                                 number)
                if review.identity(arguments.model) not in covering:
                    reviewer = watch_reviewer(None)
            changed = watch.drop(root, session, repo, number, arguments.role, arguments.model, reviewer)
        else:
            changed = watch.remove(root, session, repo, number, arguments.role, arguments.model,
                                   excluded=command == "restore")
        done = {"remove": "removed", "drop": "dropped", "restore": "restored"}[command]
        if json_output:
            print(json_text({done: changed}))
        for line in [] if json_output else changed:
            print(f"{done} {line}")
        if not changed and not json_output:
            print(f"unchanged: the session had nothing to {command} for {arguments.target} {arguments.role}")
    elif command == "take":
        events = watch.take(root, session, time.time())
        if json_output:
            print(json_text({"session": session, "events": events}))
        for line in [] if json_output else events:
            print(line)
    elif command == "renew":
        watch.renew(root, session, arguments.deliverer, time.time())
        print(f"renewed {session}")
    elif command == "stream":
        try:
            watch.stream(root, session, lambda line: print(line, flush=True),
                         lambda: watch.ensure_daemon(root, version, newer_release))
        except KeyboardInterrupt:
            pass
    return 0


def open_editor(path: Path) -> None:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise EnvironmentError("an interactive terminal is required to open an editor")
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if not editor:
        raise EnvironmentError("set VISUAL or EDITOR before opening a project")
    try:
        subprocess.run([*shlex.split(editor), str(path)], check=True)
    except FileNotFoundError as error:
        raise EnvironmentError(f"editor not found: {editor}") from error
    except subprocess.CalledProcessError as error:
        raise EnvironmentError(f"editor exited with status {error.returncode}") from error


def emit_path(store: ProjectStore, path: Path, json_output: bool, action: str) -> None:
    relative = store._relative(path)
    if json_output:
        print(json_text({"action": action, "path": relative}))
    else:
        print(relative)


def config_start(arguments: argparse.Namespace) -> Path:
    """Where the walk begins: the repository root, or the working directory.

    Configuration is useful outside a repository -- the user layer alone still
    answers -- so a missing repository is not an error here, unlike everywhere
    else in this CLI.
    """

    if arguments.root:
        return arguments.root.resolve()
    try:
        return discover_git_root(Path.cwd())
    except EnvironmentError:
        return Path.cwd().resolve()


def format_value(value: object) -> str:
    """Render a scalar the way the TOML file spells it.

    Booleans matter: `str(True)` is `True`, which no shell comparison against a
    config file's `true` will match.
    """

    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (str, int, float)):
        return str(value)
    # An array or table, which may itself contain a date.
    return json.dumps(value, sort_keys=True, default=json_scalar)


def config_file(arguments: argparse.Namespace) -> Path:
    """The file `set` and `unset` change: the repository's own unless `--user` or `--file` names another."""

    if arguments.file:
        path = arguments.file.absolute()
        if not path.parent.is_dir():
            raise UsageError(f"{path.parent} is not a directory; --file creates a file but not its directory")
        return path
    if arguments.scope == "user":
        return user_config_path()
    if arguments.root:
        return arguments.root.resolve() / CONFIG_NAME
    try:
        return discover_git_root(Path.cwd()) / CONFIG_NAME
    except EnvironmentError as error:
        raise EnvironmentError(f"{error}; pass --user or --file to name a configuration file") from error


def report_override(config: Optional[Config], change: Change) -> None:
    """Say on stderr when the merged configuration here does not give the value just written."""

    if config is None:
        return
    effective = config.get(change.key)
    if same_value(effective, change.new):
        return
    source = config.source(change.key)
    if source is not None:
        print(f"project: {source} sets {change.key} = {format_value(redact(change.key, effective))}, which applies "
              "here", file=sys.stderr)
    else:
        print(f"project: {change.path} is not read here; 'project config paths' lists the files that are",
              file=sys.stderr)


def change_config(arguments: argparse.Namespace) -> int:
    if arguments.config_command == "set" and arguments.key in SECRETS:
        raise UsageError(f"{arguments.key} holds the relay's private key, which a command line would show; run "
                         "`project agent key join` in a terminal to copy a key from another machine, or "
                         "`project agent key init` to make one")
    if arguments.config_command == "set" and (arguments.key + ".").startswith("agent.peers."):
        raise UsageError(f"{arguments.key} decides whose agents can post to your inbox, so only a terminal sets it; "
                         "run `project agent peer add <name> <public-key>` in a terminal")
    path = config_file(arguments)
    # The peer and key commands change ~/.projector.toml too, so a change to it holds their lock, an override's
    # included.
    user = path.resolve() == user_config_path().resolve()
    with relay.config_lock() if user else contextlib.nullcontext():
        if arguments.config_command == "set":
            change = write_value(path, arguments.key, parse_value(arguments.key, arguments.value), arguments.override)
        else:
            change = unset_value(path, arguments.key, arguments.override)
    try:
        config: Optional[Config] = load_config(config_start(arguments))
    except ConfigError:
        config = None
    # A file the repository tracks applies from the default branch, so a change to its working copy waits there.
    written = change.path.parent.resolve() / change.path.name
    waits = config.committed.get(written) if config is not None and change.action != "unchanged" else None
    if arguments.json_output:
        print(json_text({"action": change.action, "key": change.key, "old": redact(change.key, change.old),
                         "new": redact(change.key, change.new), "file": str(change.path),
                         "override": change.override, **({"takes_effect_on_merge_to": waits} if waits else {})}),
              flush=True)
    else:
        shown = "" if change.new is None else f" = {format_value(redact(change.key, change.new))}"
        table = "" if change.override is None else f" under [override.{change.override}]"
        pending = f"; takes effect once this change merges to {waits}" if waits else ""
        print(f"{change.action} {change.key}{shown}{table} in {change.path}{pending}", flush=True)
    if not waits:
        report_override(config, change)
    return 0


def allow_destination(arguments: argparse.Namespace) -> int:
    path = allowed_path()
    if arguments.list:
        if arguments.key is not None:
            raise UsageError("config allow --list takes no key or value")
        entries = approvals(path)
        if arguments.json_output:
            print(json_text({"allowed": entries}))
            return 0
        for entry in entries:
            print(f"{entry.get('key')} = {format_value(entry.get('value'))}  # for {entry.get('source') or 'no file'}, "
                  f"allowed {entry.get('allowed_at')}")
        return 0
    if arguments.key is None or arguments.value is None:
        raise UsageError("config allow needs a key and a value, or --list")
    key = arguments.key
    value = parse_value(key, arguments.value) if key in SETTINGS else arguments.value
    if arguments.remove:
        removed = disallow(path, key, value)
        print(f"{'removed' if removed else 'no approval of'} {key} = {format_value(value)}")
        return 0 if removed else 1
    if not is_destination(key):
        raise UsageError(f"{key} is not a destination, so it needs no allowing; the destinations are "
                         f"{', '.join(sorted(DESTINATIONS)) or 'none yet'}")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise EnvironmentError("project config allow records your consent, so it runs only with a terminal on "
                               "standard input and output, where no agent can run it; run it yourself in a terminal")
    config = load_config(config_start(arguments))
    source = config.source(key)
    if source is not None and same_value(config.get(key), value):
        print(f"{source} sets {key} = {format_value(value)}.")
    else:
        source = None
        print(f"No file here sets {key} = {format_value(value)}.")
    answer = input(f"Send your data to {format_value(value)} wherever a committed file sets {key} to it? [y/N] ")
    if answer.strip().lower() not in ("y", "yes"):
        print(f"{key} = {format_value(value)} is not allowed")
        return 1
    allow(path, key, value, str(source.path) if source else None, time.time())
    print(f"allowed {key} = {format_value(value)}")
    return 0


def run_config(arguments: argparse.Namespace) -> int:
    if arguments.config_command in ("set", "unset"):
        return change_config(arguments)
    if arguments.config_command == "allow":
        return allow_destination(arguments)
    config = load_config(config_start(arguments))
    warn_ignored(config)
    command = arguments.config_command

    if command == "get":
        value = config.get(arguments.key)
        if value is None:
            value = arguments.default
            source = None
        else:
            value = redact(arguments.key, value)
            source = config.source(arguments.key)
        if arguments.json_output:
            print(
                json_text(
                    {
                        "key": arguments.key,
                        "value": value,
                        "source": source.location if source else None,
                        "override": source.override if source else None,
                    }
                )
            )
        elif value is not None:
            print(format_value(value))
        # Unset and undefaulted is not an error, it is an answer -- report it
        # in the exit status so a caller can branch without parsing output.
        return 0 if value is not None else 1

    if command == "list":
        flat = config.flat()
        if arguments.json_output:
            print(
                json_text(
                    {
                        "config": redact("", config.values),
                        "sources": {key: source.location for key, source in config.sources.items()},
                        "overrides": {key: source.override for key, source in config.sources.items()
                                      if source.override is not None},
                        "notes": [{"file": str(path), "note": note} for path, note in config.notes],
                    }
                )
            )
        else:
            for path, note in config.notes:
                print(f"project: {path}: {note}", file=sys.stderr)
            for key in sorted(flat):
                print(f"{key} = {format_value(redact(key, flat[key]))}  # {config.source(key)}")
        return 0

    if arguments.json_output:
        print(json_text({"paths": [str(source) for source in config.paths]}))
    else:
        for path, note in config.notes:
            print(f"project: {path}: {note}", file=sys.stderr)
        for source in config.paths:
            print(source)
    return 0


def emit_files(files: list[FileAction], json_output: bool, pages: Optional[dict] = None,
               readme: bool = True) -> None:
    """Report what `init` did, one line per file, or one JSON document.

    In a repository, the top-level `action` and `path` still describe the
    projects README, as they did before `init` managed more than that file, so
    a consumer written against the earlier shape keeps working; `files` lists
    everything. Outside one there is no README, and `files` is the whole report.
    """

    for entry in files:
        if entry.note:
            print(f"project: {entry.note}", file=sys.stderr)
    if json_output:
        print(
            json_text(
                {
                    **({"action": files[0].action, "path": files[0].path} if readme else {}),
                    "files": [{"path": entry.path, "action": entry.action} for entry in files],
                    **({"site": pages} if pages is not None else {}),
                }
            )
        )
    else:
        for entry in files:
            print(f"{entry.action} {entry.path}")


def instructions_enabled(root: Path) -> bool:
    """`instructions.enabled` from configuration; unset means enabled."""

    return load_config(root).setting("instructions.enabled") is not False


def instructions_ios(root: Path) -> Optional[bool]:
    """Whether the Projector section carries the iOS rules, from `instructions.ios`, or true when `ios.project`
    names the app's project; None leaves it to whether the repository has an iOS Xcode project."""

    config = load_config(root)
    chosen = config.setting("instructions.ios")
    if chosen is None and config.setting("ios.project"):
        return True
    return chosen


def configured_projects_dir(root: Path) -> Optional[Path]:
    """`projects.dir` from configuration, when the flag did not supply one, refused when it leads outside the
    repository, whichever file sets it, since a project's plans live in its repository."""

    config = load_config(root)
    configured = config.setting("projects.dir")
    if configured is None:
        return None
    config.confine("projects.dir", root / configured, (root,))
    return Path(configured)


def configured_prepare(root: Path) -> Optional[str]:
    """`site.prepare` from configuration: the command that generates what the site copies."""

    return load_config(root).setting("site.prepare") or None


def allowed_prepare_file() -> Path:
    """Where the commands a user allowed are remembered: user state, not a checkout or its config."""
    state = os.environ.get("XDG_STATE_HOME")
    return (Path(state) if state else Path.home() / ".local" / "state") / "projector" / "allowed-prepare"


def prepare_key(root: Path, command: str) -> str:
    return hashlib.sha256(f"{root.resolve()}\n{command}".encode()).hexdigest()


def prepare_command(root: Path, arguments: argparse.Namespace) -> Optional[str]:
    """The command to run before building, or None.

    site.prepare comes from the checkout, so a branch someone else wrote, or a
    clone of a repository you have never looked at, would otherwise run its
    own shell command as you the moment you preview its docs. Locally it runs
    only once you allow that exact command for that checkout; a changed
    command needs allowing again. A deploy runs it unasked, since the workflow
    builds only what was merged to the default branch, and a --prepare given
    on the command line is already your choice.
    """
    if arguments.no_prepare:
        return None
    if arguments.prepare:
        return arguments.prepare
    command = configured_prepare(root)
    if not command or os.environ.get("GITHUB_ACTIONS") == "true":
        return command
    key = prepare_key(root, command)
    allowed = allowed_prepare_file()
    if allowed.is_file() and key in allowed.read_text(encoding="utf-8").split():
        return command
    if arguments.allow_prepare:
        allowed.parent.mkdir(parents=True, exist_ok=True)
        with allowed.open("a", encoding="utf-8") as remembered:
            remembered.write(key + "\n")
        return command
    print(f"site.prepare is not allowed for this checkout, so the site is built without it:\n  {command}\n"
          f"Rerun with --allow-prepare to allow this exact command here.", file=sys.stderr)
    return None


def run_prepare(root: Path, command: str) -> None:
    """Run the prepare command in the checkout, through the system shell, as a Makefile target would run."""
    # The command comes from the repository, so say what runs before it runs.
    print(f"preparing the site: {command}", file=sys.stderr, flush=True)
    result = subprocess.run(command, shell=True, cwd=root)
    if result.returncode:
        raise summary.SummaryError(f"the prepare command exited with status {result.returncode}: {command}")


NOT_HOSTED = 3


def review_rules(json_output: bool) -> int:
    """`review rules`: whether the user's settings allow every command Projector's permission rules name,
    exiting 1 when one may not.

    `--json` also says whether each file allows `project summary publish`,
    which a file lacking newer rules can still do, so a session whose publish
    was refused can tell a missing rule from a matching one.

    It asks `allow_commands` only to report, so it writes nothing, and a review
    loop can run it before its first publish rather than learn of a refusal on
    one pull request mid-loop. The rules belong in the person's own settings,
    which only a person at a terminal adds, so the closing line asks for them
    rather than naming a command an agent could run.
    """

    # Without the hint, a missing rule's note names no command, since the
    # agent that runs this check must not add the rules itself.
    files = allow_commands(apply=False, hint=False)
    allowed = all(entry.action == "unchanged" for entry in files)
    if json_output:
        publish = permissions.publish_allowed()
        print(json.dumps({"allowed": allowed,
                          "files": [{"path": entry.path, "allowed": entry.action == "unchanged",
                                     "summary_publish": publish.get(entry.path, False)}
                                    for entry in files]}, indent=2))
    else:
        for entry in files:
            print(f"{'allows' if entry.action == 'unchanged' else 'lacks'} {entry.path}")
    # The file lines first, so the reasons below them read in order on a terminal or in one captured stream.
    sys.stdout.flush()
    for entry in files:
        if entry.note:
            print(f"project: {entry.note}", file=sys.stderr)
    if not allowed:
        print("project: without these rules, the host can ask before, or its automatic approval refuse, Projector's "
              "commands, such as a review's publish, unless the repository's own or managed settings allow them; "
              "ask the user to run `project init` "
              "in a terminal, or to add the rules above, and do not run `project init --publish-rule` to add them "
              "yourself", file=sys.stderr)
    return 0 if allowed else 1


def incremental_enabled(checkout: Path) -> bool:
    """`review.incremental` from the review's checkout; unset means incremental reviews are on."""

    return load_config(checkout).setting("review.incremental") is not False


def counted_reviewer(arguments: argparse.Namespace) -> str:
    """The reviewer whose reviews `review status`, `review suggestions`, and `review follow-ups` count beside the
    repository's accounts, found as `setup` finds it: --reviewer, then review.username, then the authenticated
    user."""
    try:
        configured = load_config(review.checkout_root(Path.cwd())).get("review.username")
    except ProjectorError:
        configured = None
    return arguments.reviewer or (configured if isinstance(configured, str) and configured else None) \
        or review.authenticated_login()


def review_status(root: Path, arguments: argparse.Namespace) -> int:
    """`review status`: the newest Projector verdict on a pull request's head, whatever it is; exit 1 only
    when the pull request cannot be read."""
    repo = review.find_repo(root, arguments.pr, arguments.repo, Path.cwd())
    result = review.status(repo, arguments.pr, counted_reviewer(arguments), counted_logins(Path.cwd()))
    print(json.dumps(result, indent=2) if arguments.json_output else "\n".join(review.status_lines(result)))
    return 0


def review_listed(root: Path, arguments: argparse.Namespace) -> int:
    """`review suggestions` and `review follow-ups`: the suggestions fix-pr decides on a pull request's head,
    or the follow-ups it takes on once the pull request merges, printing nothing when there are none; exit 1
    only when the pull request cannot be read."""
    repo = review.find_repo(root, arguments.pr, arguments.repo, Path.cwd())
    lister = review.suggestions if arguments.review_command == "suggestions" else review.follow_ups
    items = lister(repo, arguments.pr, counted_reviewer(arguments), counted_logins(Path.cwd()))
    if arguments.json_output:
        print(json.dumps(items, indent=2))
    elif items:
        print(review.listed_text(items))
    return 0


def review_draft(arguments: argparse.Namespace) -> int:
    """`review hold` and `review ready`: convert your pull request in `--repo`, or else in the repository of
    the checkout it runs in, to a draft, or mark it ready for review."""
    hold = arguments.review_command == "hold"
    repo = review.named_repo(arguments.repo, Path.cwd(),
                             "to hold a pull request in" if hold else "to mark a pull request ready in")
    result = review.set_draft(repo, arguments.pr, hold)
    root = watch.state_root()
    if result["changed"] and watch.held(root):
        watch.request_refresh(root, [(repo, arguments.pr)])
    print(json.dumps(result, indent=2) if arguments.json_output else "\n".join(review.draft_lines(result)))
    return 0


def counted_logins(checkout: Path) -> tuple[str, ...]:
    """The logins `review.reviewers` names in the checkout's configuration, whose verdicts count beside the
    reviewer's; none when there is no checkout to read it from."""
    try:
        return review.extra_reviewers(load_config(review.checkout_root(checkout)).get("review.reviewers"))
    except ProjectorError:
        return ()


def labels_enabled(checkout: Path) -> bool:
    """Whether `review.labels` lets the review commands change the `reviewing` and `clean` labels; on unless the
    checkout's configuration turns it off, or when there is no checkout to read it from."""
    try:
        return load_config(review.checkout_root(checkout)).get("review.labels") is not False
    except ProjectorError:
        return True


def review_run(arguments: argparse.Namespace) -> int:
    """`review run`: one head's review by an agent, in the state the agent's own review commands use."""
    checkout = review.checkout_root(arguments.checkout or Path.cwd())
    config = load_config(checkout)
    username = config.get("review.username")
    return headless.run(review.state_dir(None), arguments.pr, checkout, model=arguments.model, agent=arguments.agent,
                        configured_runner=config.get("review.runner"),
                        configured_reviewer=username if isinstance(username, str) and username else None,
                        effort=arguments.effort, mode=arguments.permission_mode, timeout_minutes=arguments.timeout,
                        rereview=arguments.rereview, loop=arguments.loop, plugin_dir=arguments.plugin_dir,
                        labels=labels_enabled(checkout), context_listed=config.get("review.context_repos"),
                        also=review.extra_reviewers(config.get("review.reviewers")))


def run_review(arguments: argparse.Namespace) -> int:
    if arguments.review_command == "rules":
        return review_rules(arguments.json_output)
    if arguments.review_command == "workflow":
        print(review.clean_workflow_text(), end="")
        return 0
    if arguments.review_command == "ci-workflow":
        config = load_config(discover_git_root(Path.cwd()))
        agents = ci.parse_agents(arguments.agents or config.get("review.ci_agents") or "claude")
        print(ci.workflow_text(arguments.action_ref, agents, ci_app(config, arguments.app)[1],
                               ci_runs_on(config, arguments.runs_on), ci_credential(config, arguments.credential),
                               ci_effort(config, arguments.effort, agents)),
              end="")
        return 0
    if arguments.review_command in ("hold", "ready"):
        return review_draft(arguments)
    if arguments.review_command == "run":
        return review_run(arguments)
    root = review.state_dir(arguments.state_dir)
    if arguments.review_command == "status":
        return review_status(root, arguments)
    if arguments.review_command in ("suggestions", "follow-ups"):
        return review_listed(root, arguments)
    if arguments.review_command == "prune":
        result = review.prune(root, arguments.repo, arguments.apply)
        print(json.dumps(result, indent=2) if arguments.json_output else "\n".join(review.prune_lines(result)))
        return 1 if result["failed"] else 0
    loop = review.valid_loop(arguments.loop)
    command = arguments.review_command
    if command == "finish":
        result = review.finish(root, arguments.pr, arguments.repo, arguments.model, arguments.force, Path.cwd(),
                               labels_enabled(Path.cwd()))
        print(json.dumps(result, indent=2) if arguments.json_output else "\n".join(review.finish_lines(result)))
        return 0
    if command == "setup":
        checkout = arguments.checkout or Path.cwd()
        try:
            configured = load_config(review.checkout_root(checkout)).get("review.username")
        except review.ReviewError:
            configured = None
        state = review.setup(root, arguments.pr, checkout, arguments.repo, arguments.reviewer,
                             configured if isinstance(configured, str) else None,
                             arguments.model, loop, arguments.rereview, arguments.replace, labels_enabled(checkout),
                             counted_logins(checkout))
    else:
        repo = review.find_repo(root, arguments.pr, arguments.repo, Path.cwd())
        if command == "census":
            # Every model's threads are counted alike, so the model a loop passes only picks the review whose
            # lock census touches, a lookup that refuses nothing, and is checked here.
            if arguments.model is not None:
                review.model_key(arguments.model)
            result = review.census(repo, arguments.pr, root, arguments.model, loop)
            if arguments.json_output:
                print(json.dumps(result, indent=2))
            else:
                print("\n".join(review.census_lines(result)))
            return 0
        if command == "release":
            model = review.find_model(root, repo, arguments.pr, arguments.model)
            released = review.release(review.Paths(root, repo, arguments.pr, model)) if model else []
            if arguments.json_output:
                print(json.dumps({"released": [str(p) for p in released]}, indent=2))
            else:
                print(f"released {len(released)} lock{'' if len(released) == 1 else 's'} for {repo}#{arguments.pr}"
                      + (f" by model {model}" if model else ""))
            return 0
        paths = review.review_paths(root, repo, arguments.pr, arguments.model)
        if command == "settle":
            result = review.settle(paths, arguments.thread, arguments.result, arguments.body, loop)
            print(json.dumps(result, indent=2) if arguments.json_output else "\n".join(review.settle_lines(result)))
            return 0
        if command == "interdiff":
            state = review.read_state(paths)
            review.touch_head(paths, state, loop)
            if arguments.since_move:
                result = review.moved_change(state)
                if arguments.json_output:
                    print(json.dumps(result, indent=2))
                else:
                    print("\n".join(review.moved_lines(result, state["base_ref"])))
                return 0 if result["measured"] else 1
            enabled = incremental_enabled(Path(state["checkout"]))
            result = review.incremental_rules(root, state, loop if loop is not None else state.get("loop"), enabled)
            if arguments.json_output:
                print(json.dumps(result, indent=2))
            else:
                print("\n".join(review.interdiff_lines(result, state["base_ref"])))
            return 0 if result["incremental"] else 1
        if command == "publish":
            state = review.read_state(paths)
            try:
                allow = load_config(Path(state["checkout"])).get("review.allow_approve") is True
            except ProjectorError:
                allow = False
            enabled = incremental_enabled(Path(state["checkout"])) if arguments.incremental else True
            result = review.publish(paths, loop, arguments.verdict, arguments.body,
                                    arguments.threads, arguments.covered, arguments.second_verdict, allow,
                                    arguments.incremental, enabled, labels_enabled(Path(state["checkout"])),
                                    counted_logins(Path(state["checkout"])))
            if arguments.json_output:
                print(json.dumps(result, indent=2))
            else:
                print(f"published review {result['review_id']} ({result['verdict']}, {result['event']}) on "
                      f"{result['repo']}#{result['number']} at {result['sha']}"
                      + (f", incremental from {result['from'][:7]}" if result["from"] else ""))
                newest = result["newest"]
                if newest and newest["review"] != result["review_id"]:
                    print(f"the newest verdict on the head is {newest['model']}'s {newest['verdict']}, "
                          f"review {newest['review']}")
                if newest and newest["verdict"] == "clean" and result["open_threads"]:
                    count = result["open_threads"]
                    print(f"{count} finding thread{' is' if count == 1 else 's are'} open on the head, so it is not "
                          "signed off")
                print(f"{result['sha'][:7]} is {'signed off' if result['signed_off'] else 'not signed off'}")
                if result["status"]:
                    print(f"posted {review.REVIEW_CONTEXT} {result['status']} on {result['sha'][:7]}")
                for line in review.label_lines(result["labels"]):
                    print(line, file=sys.stderr if line.startswith("warning: ") else sys.stdout)
                if result["dismissed"]:
                    print("dismissed change request " + ", ".join(map(str, result["dismissed"])))
            return 0
        if command == "gate":
            state = review.read_state(paths)
            try:
                config = load_config(Path(state["checkout"]))
            except ProjectorError:
                config = {}
            configured, checks = config.get("review.gate"), config.get("review.gate_checks")
            result = review.gate(paths, configured if isinstance(configured, str) else None,
                                 review.parse_checks(checks if isinstance(checks, str) else None),
                                 output_to_stderr=arguments.json_output, loop=loop)
            if arguments.json_output:
                print(json.dumps(result, indent=2))
            else:
                if result["command"]:
                    print(f"review.gate ran `{result['command']}`", file=sys.stderr)
                for check in result.get("checks") or []:
                    print(f"{check['name']}: {check['conclusion'] or 'no completed run'}"
                          + (f" {check['url']}" if check["url"] else ""), file=sys.stderr)
                if result.get("reason"):
                    print(f"CI gave no evidence: {result['reason']}", file=sys.stderr)
                print(f"gate exited {result['exit_code']} at {result['sha'][:7]}", file=sys.stderr)
            return result["exit_code"]
        state = review.move(paths, loop)
    if arguments.json_output:
        print(json.dumps(state, indent=2))
    else:
        print(f"reviewing {state['repo']}#{state['number']} at {state['sha']} (head {state['heads']})")
        if command == "move":
            print(f"moved from {state['moved_from']['sha']}")
        print(f"merge base {state['base']}")
        print(f"worktree {state['worktree']}")
        print("trusted" if state["trusted"] else f"untrusted: {state['untrusted_because']}; review it by reading")
        print(f"start comment {state['start_comment']['id']} posted {state['start_comment']['created_at']}")
        if command == "setup" and arguments.replace is not None:
            print(f"deleted start comment {arguments.replace}, which this review replaces")
        for line in review.label_lines(state.get("labels")):
            print(line, file=sys.stderr if line.startswith("warning: ") else sys.stdout)
        for path in state["removed"]:
            print(f"removed the earlier head's worktree {path}")
    return 0


def inbox_session(arguments: argparse.Namespace, required: bool) -> Optional[str]:
    session = arguments.session or os.environ.get("PROJECTOR_SESSION") or None
    if required and session is None:
        raise UsageError(f"`project inbox {arguments.inbox_command}` needs the posting session: pass --session "
                         "or set PROJECTOR_SESSION")
    return session


def wake_time(until: int) -> str:
    """When a snoozed item returns, in local time, with its day when that is not today, or the raw
    timestamp of a time too far off for the clock to show."""
    try:
        wake = datetime.datetime.fromtimestamp(until / 1000)
    except (OverflowError, OSError, ValueError):
        return str(until)
    days = (wake.date() - datetime.datetime.fromtimestamp(inbox.now_ms() / 1000).date()).days
    if days == 0:
        return f"{wake:%H:%M}"
    return f"tomorrow {wake:%H:%M}" if days == 1 else f"{wake:%Y-%m-%d %H:%M}"


def item_state(item: dict) -> str:
    until = inbox.snoozed_until(item)
    if until is not None:
        return f"snoozed until {wake_time(until)}"
    answered = item.get("answer")
    if not answered:
        if item.get("unclear"):
            return "unclear"
        progress = item.get("progress")
        if progress:
            return progress["state"]
        return "started" if item.get("started") else "open"
    if answered.get("dismissed"):
        return "withdrawn" if answered.get("withdrawn") else "declined" if answered.get("declined") else "dismissed"
    if answered.get("done"):
        return "done"
    if item.get("deliveredAt"):
        return f"delivered {inbox.answer_ref(item)}"
    if inbox.live_claim(item):
        return f"delivering {inbox.answer_ref(item)}"
    return f"answered {inbox.answer_ref(item)}"


def print_item(item: dict) -> None:
    print(f"{item['ref']} {item['subject']}")
    if item.get("pr"):
        print(f"about {item['pr']}")
    if item.get("detail"):
        print(f"\n{item['detail']}\n")
    if item["kind"] == "question":
        print_choices(item)
    for option in item["choices"] if item["kind"] == "request" and item.get("choices") else []:
        print(f"- {option}")
    if item.get("start"):
        print(f"start: {item['start']}")
    if (item.get("progress") or {}).get("reason"):
        print(f"blocked: {item['progress']['reason']}")
    for said in item.get("messages") or []:
        print(f"you: {said['text']}")
    print(item_state(item))
    if (item.get("answer") or {}).get("note"):
        print(f"note: {item['answer']['note']}")


def print_choices(question: dict) -> None:
    for index, choice in enumerate(question["choices"]):
        print(f"{chr(ord('a') + index)}. {choice}{' (recommended)' if index == 0 else ''}")
    print(f"{inbox.typed_letter(question)}. type an answer with --text")


def wake_codex_delivery(session: Optional[str], item: dict) -> None:
    """Start the watch daemon when the line the item now owes goes to a Codex session, whose delivery stops
    with the daemon while the session sits idle."""
    if not inbox.owes_a_line(item):
        return
    root, now = watch.state_root(), time.time()
    names = [session] if session else [name for name in inbox.sessions()
                                       if inbox.item_file(inbox.store_root() / name, item["ref"]).is_file()]
    if any(watch.delivery(root, name, now) == "codex" for name in names):
        watch.ensure_daemon(root, distribution_version(), newer_release)


def run_console() -> int:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise EnvironmentError("project console needs a terminal; run it in its own window or split")
    try:
        import curses  # noqa: F401
    except ImportError as error:
        raise EnvironmentError("project console needs Python's curses module, which this Python lacks; run "
                               "`project inbox list` and `project watch list` instead") from error
    from . import agent_console as console
    return console.main(wake=wake_codex_delivery,
                        ensure=lambda: watch.ensure_daemon(watch.state_root(), distribution_version(), newer_release,
                                                           runtime_protocol=2))


def listed_entries(session: Optional[str], everything: bool = False) -> tuple[Optional[str], list[dict]]:
    """The relay location whose inbox `list` reads, and its entries, all of them with `everything`."""
    root = watch.state_root()
    session = watch.session_id(session, required=False)
    location, repo, _ = repo_inbox.place(root, session)
    return location, repo_inbox.repo_items(root, session, location, repo, everything=everything)


def post_to_peers(arguments: argparse.Namespace, root: Path, now: float) -> int:
    command = arguments.inbox_command
    if getattr(arguments, "start", None) is not None:
        raise UsageError("a request to a peer takes no --start: its start action would be theirs to run")
    session = watch.session_id(arguments.session)
    registration = agents.record(root, session)
    if registration is None:
        raise repo_inbox.RepoInboxError("this session is not registered, so a peer's reply could not reach it; run "
                                        "`project agent register` first")
    location = agents.location_of(registration)
    if not location:
        waits = registration.get("relay") == "waiting"
        raise repo_inbox.RepoInboxError(agents.waiting_text(
            registration["location"], registration.get("location_source") or "", registration.get("allow") or ())
            if waits and registration.get("location") else relay.NO_ORIGIN)
    if refused := relay.location_refusal(root, location, registration.get("repo")):
        raise repo_inbox.RepoInboxError(f"the relay is off for this session, so nothing can reach a peer: {refused}")
    key = repo_inbox.sealing_key()
    detail = arguments.detail_file.read_text(encoding="utf-8") if arguments.detail_file else arguments.detail
    if command == "ask":
        inbox.check(arguments.question, arguments.recommend, arguments.option, arguments.pr)
        subject = arguments.question
        choices: Optional[list[str]] = [arguments.recommend.strip(), *(option.strip() for option in arguments.option)]
    elif command == "tell":
        inbox.check_subject("notice", arguments.notice, arguments.pr)
        subject, choices = arguments.notice, None
    else:
        inbox.check_subject("request", arguments.request, arguments.pr)
        inbox.check_request_options(arguments.option)
        subject, choices = arguments.request, [option.strip() for option in arguments.option] or None
    kind = {"ask": "question", "tell": "notice", "request": "request"}[command]
    posted = repo_inbox.post(root, location, Path.cwd(), key, configured_peers(), arguments.to, session,
                             registration, kind, subject, detail=detail, choices=choices, pr=arguments.pr, now=now,
                             scope=arguments.scope_repo)
    watch.ensure_daemon(root, distribution_version(), newer_release)
    public = relay.visibility(root, location) != "PRIVATE"
    leaves = agents.leaving(posted[0], [entry["peer"] for entry in posted]) if posted else ""
    if arguments.json_output:
        print(json_text({"items": posted, "delivery": "relay (queued)",
                         **({"reminder": relay.PUBLIC_REMINDER} if public else {}),
                         **({"leaves": leaves} if leaves else {})}))
        return 0
    for entry in posted:
        print(f"{entry['ref']} to {entry['peer']}, {entry['id']}; delivery: relay (queued)")
    for said in (relay.PUBLIC_REMINDER if public else "", leaves):
        if said:
            print(said)
    return 0


RESPONSES = {"answer": "answer", "done": "done", "decline": "declined", "dismiss": "dismissed", "reply": "reply"}


def run_repo_inbox(arguments: argparse.Namespace, ref: Optional[str], letter: Optional[str]) -> int:
    """A command on the repository inbox: one posting to a peer with --to, or one on an entry such as r3."""
    root, now = watch.state_root(), time.time()
    command = arguments.inbox_command
    if command in ("ask", "tell", "request"):
        return post_to_peers(arguments, root, now)
    session = watch.session_id(arguments.session, required=False)
    repo, reader, cwd = repo_inbox.place(root, session)
    if not repo:
        raise repo_inbox.RepoInboxError(f"{ref} names a repository inbox entry, and this checkout has no relay "
                                        "location; run it in a checkout that has one, or pass a registered --session")
    entry = repo_inbox.by_ref(root, repo, ref)
    if command == "show":
        if arguments.json_output:
            print(json_text({"item": {**entry, "line": repo_inbox.labeled(entry, reader)},
                             "notice": repo_inbox.NOTICE,
                             "private_notice": agents.private_notice(entry, reader) or None}))
        else:
            print(repo_inbox.show_text(entry, repo_inbox.entries(root, repo), reader))
        return 0
    if command not in (*RESPONSES, "snooze", "close", "reopen"):
        raise inbox.InboxError(f"`{command}` takes a session's item, not a repository inbox entry such as {ref}")
    if getattr(arguments, "note", None):
        raise UsageError("--note goes with a session's item; put what the peer should read in --text")
    if entry["role"] == repo_inbox.LOCAL:
        repo_inbox.change_local(root, repo, entry, command)
        print(json_text({"items": [entry]}) if arguments.json_output else f"dismissed {ref} on this machine")
        return 0
    key = repo_inbox.sealing_key()
    if command in RESPONSES and (entry["role"] == "incoming" or command != "dismiss"):
        if arguments.responder is None:
            raise UsageError(f"say who responds to {ref}, a peer's entry: --as user from the panel or console, or "
                             "--as agent when the user told you to")
        text = getattr(arguments, "text", None)
        if command == "reply" and text == "-":
            text = sys.stdin.read()
        found = repo_inbox.respond(root, repo, cwd, key, configured_peers(), ref, RESPONSES[command],
                                   by=arguments.responder, letter=letter, text=text, close=arguments.close,
                                   session=session, registration=agents.record(root, session) if session else None,
                                   now=now, origin=agents.origin_fields(root, reader, now))
        watch.ensure_daemon(root, distribution_version(), newer_release)
        leaves = agents.leaving(found["reply"], [found["peer"]]) if command == "reply" and found["reply"] else ""
        if arguments.json_output:
            print(json_text({"item": found, **({"leaves": leaves} if leaves else {})}))
        else:
            sent = f"sent {found['peer']} your {RESPONSES[command]}" if found["reply"] else "nothing sent"
            print(f"{ref}: {sent}; {'closed' if found['closes'] else 'kept open'}")
            if leaves:
                print(leaves)
        return 0
    if command == "dismiss":
        cleared = repo_inbox.dismiss(root, repo, cwd, key, ref, now)
        result: dict = {"items": cleared}
        said = f"dismissed {', '.join(found['ref'] for found in cleared)} on all your machines"
    elif command == "snooze":
        result = {"item": repo_inbox.snooze(root, repo, cwd, key, ref, arguments.minutes, now)}
        said = f"{ref} snoozed for {arguments.minutes} minutes on all your machines"
    elif command == "close":
        result = {"item": repo_inbox.close(root, repo, cwd, key, ref, now)}
        said = f"closed {ref}; its replies wake no one, and it leaves {entry.get('peer') or 'the peer'}'s inbox"
    else:
        if arguments.claim is not None:
            raise UsageError("--claim goes with a session's item; `reopen` on an entry such as r3 takes --text")
        result = {"item": repo_inbox.reopen(root, repo, cwd, key, configured_peers(), ref, arguments.text, now)}
        said = f"reopened {ref}; {entry.get('peer') or 'the peer'} sees it again, and their replies wake you"
    watch.ensure_daemon(root, distribution_version(), newer_release)
    print(json_text(result) if arguments.json_output else said)
    return 0


def run_inbox(arguments: argparse.Namespace) -> int:
    command = arguments.inbox_command
    json_output = arguments.json_output
    written = getattr(arguments, "reference", None)
    ref, letter = inbox.parse_reference(written) if written is not None else (None, None)
    if letter is not None and command != "answer":
        raise inbox.InboxError(f"`{command}` takes the item's reference, {ref}, without an answer letter")
    if getattr(arguments, "scope_repo", None) and not arguments.to:
        raise UsageError("--repo scopes an item you post to a peer, so it goes with --to")
    if (ref is not None and inbox.in_repository(ref)) or getattr(arguments, "to", None):
        return run_repo_inbox(arguments, ref, letter)
    if command in ("claim", "delivered", "reopen", "watch"):
        from . import runtime
        session = inbox_session(arguments, command == "watch")
        if session is None and ref is not None:
            session = inbox.locate(None, ref).parent.name
        if session and runtime.managed(watch.session_folder(watch.state_root(), session)):
            raise UsageError("This session's managed worker owns inbox delivery; use the Projector console")
    if command in ("reply", "close"):
        raise inbox.InboxError(f"`{command}` takes a repository inbox entry, such as r3, not a session's item")
    if command == "reopen" and arguments.claim is None:
        raise UsageError("`reopen` on a session's item takes the --claim token `claim` printed")
    if command in ("ask", "tell", "request"):
        detail = arguments.detail_file.read_text(encoding="utf-8") if arguments.detail_file else arguments.detail
        session = inbox_session(arguments, True)
        posted = {"detail": detail, "pr": arguments.pr, "agent": arguments.agent}
        if command == "ask":
            item = inbox.ask(session, arguments.question, arguments.recommend, arguments.option, **posted)
        elif command == "tell":
            item = inbox.tell(session, arguments.notice, **posted)
        else:
            item = inbox.request(session, arguments.request, start=arguments.start, options=arguments.option,
                                 **posted)
        print(json_text({"item": item}) if json_output else item["ref"])
    elif command == "list":
        session = inbox_session(arguments, False)
        names = [] if arguments.repo or arguments.relay else [session] if session else inbox.sessions()
        rows = [{**item, "session": name} for name in names
                for item in inbox.load_items(inbox.session_dir(name))
                if arguments.all or not item.get("deliveredAt")]
        location, entries = listed_entries(session, arguments.relay)
        if json_output:
            print(json_text({"items": [*rows, *entries], "repo": location, "location": location}))
        for row in [] if json_output else rows:
            columns = [row["ref"], row["kind"], item_state(row), row["subject"]]
            print("\t".join(columns if session else [row["session"], *columns]))
        for row in [] if json_output else entries:
            columns = [row["ref"], f"{row['role']} {row['kind']}" if row["role"] != "reply" else "reply",
                       row["state"], row["line"]]
            print("\t".join(columns if session else [row["location"], *columns]))
    elif command == "show":
        item = inbox.find(inbox_session(arguments, False), ref)
        if json_output:
            print(json_text({"item": item}))
        else:
            print_item(item)
    elif command in ("answer", "dismiss", "withdraw"):
        session = inbox_session(arguments, False)
        item = (inbox.answer(session, ref, letter, arguments.text, arguments.note) if command == "answer"
                else inbox.dismiss(session, ref, withdrawn=command == "withdraw"))
        wake_codex_delivery(session, item)
        done = {"answer": "answered", "dismiss": "dismissed", "withdraw": "withdrew"}[command]
        print(json_text({"item": item}) if json_output else f"{done} {inbox.answer_ref(item)}")
    elif command in ("done", "decline"):
        record = inbox.done if command == "done" else inbox.decline
        session = inbox_session(arguments, False)
        item = record(session, ref, arguments.text, arguments.note)
        wake_codex_delivery(session, item)
        print(json_text({"item": item}) if json_output else f"{item_state(item)} {item['ref']}")
    elif command in ("start", "ready", "block", "unclear"):
        session = inbox_session(arguments, False)
        if command == "start":
            item = inbox.start(session, ref, arguments.action)
        elif command == "unclear":
            item = inbox.unclear(session, ref, arguments.subject, arguments.detail)
        elif command == "ready":
            item = inbox.ready(session, ref)
        else:
            item = inbox.block(session, ref, arguments.reason)
        wake_codex_delivery(session, item)
        print(json_text({"item": item}) if json_output else f"{item_state(item)} {item['ref']}")
    elif command == "discuss":
        if ref is not None and arguments.pr is not None:
            raise inbox.InboxError("`discuss` takes an item's number, to write about that item, or --pr, to write "
                                   "about a pull request, not both")
        session = inbox_session(arguments, ref is None)
        item = (inbox.discuss(session, ref, arguments.text) if ref is not None
                else inbox.send(session, arguments.text, pr=arguments.pr))
        wake_codex_delivery(session, item)
        print(json_text({"item": item}) if json_output else f"discussed {ref}" if ref is not None else item["ref"])
    elif command == "revise":
        detail = arguments.detail_file.read_text(encoding="utf-8") if arguments.detail_file else arguments.detail
        options = [] if arguments.no_options else arguments.option
        item = inbox.revise(inbox_session(arguments, False), ref, question=arguments.question, detail=detail,
                            recommend=arguments.recommend, options=options, request=arguments.request,
                            start=arguments.start, notice=arguments.notice)
        print(json_text({"item": item}) if json_output else f"revised {item['ref']}")
    elif command == "snooze":
        item = inbox.snooze(inbox_session(arguments, False), ref, arguments.minutes)
        print(json_text({"item": item}) if json_output else f"{item['ref']} {item_state(item)}")
    elif command == "restore":
        session = inbox_session(arguments, False)
        item = inbox.restore(session, ref)
        wake_codex_delivery(session, item)
        print(json_text({"item": item}) if json_output else f"restored {item['ref']}")
    elif command == "claim":
        item = inbox.claim(inbox_session(arguments, False), ref, arguments.renew)
        token, text = item["claim"]["token"], inbox.message(item)
        print(json_text({"token": token, "text": text, "item": item}) if json_output
              else f"{token}\t{text}")
    elif command in ("delivered", "reopen"):
        item = inbox.settle(inbox_session(arguments, False), ref, arguments.claim,
                            delivered=command == "delivered")
        print(json_text({"item": item}) if json_output
              else f"{'delivered' if command == 'delivered' else 'reopened'} {item['ref']}")
    elif command == "watch":
        session = inbox_session(arguments, True)

        def send(line: str) -> None:
            # A watcher reads one event a line, so JSON here stays on one line too.
            print(json.dumps({"schema_version": 2, "text": line}, ensure_ascii=False) if json_output else line,
                  flush=True)

        while True:
            inbox.deliver_pass(session, send)
            if arguments.once:
                return 0
            time.sleep(arguments.interval)
    return 0


def init_from_published(arguments: argparse.Namespace) -> None:
    """Copy pull request `--pr`'s newest published summary to `--summary`, as `serve.newest_summary` chooses it.

    The remote's summaries ref is fetched first. When that fails, the copy
    this checkout already has answers, with this checkout's own ref.
    """
    from .site import serve

    if arguments.diff:
        raise UsageError("--from-published copies a summary and reads no diff; pass --diff to `summary refresh`")
    remote = arguments.remote or "origin"
    if arguments.checkout is not None and not arguments.checkout.is_dir():
        raise UsageError(f"--checkout {arguments.checkout} is not a directory")
    root = summary.checkout_root(arguments.checkout)
    if root is None:
        raise summary.SummaryError(f"--from-published reads the summaries ref, so run it in a checkout of "
                                   f"{arguments.repo}, or name one with --checkout")
    slug = summary.repo_slug(summary.git("-C", str(root), "remote", "get-url", remote))
    if slug and slug.lower() != arguments.repo.lower():
        raise summary.SummaryError(f"{remote} is {slug}, but --repo is {arguments.repo}")
    reason = serve.fetch_summaries(root, remote)
    if reason:
        print(f"reading the summaries this checkout already has; could not fetch {remote}'s: {reason}",
              file=sys.stderr)
    head = (arguments.head or "").lower()
    found = serve.newest_summary(root, remote, arguments.pr, head)
    if found is None:
        raise summary.SummaryError(f"{remote} has no summary of {arguments.repo}#{arguments.pr}"
                                   f"{f' at {head}' if head else ''}, and neither does this checkout; run "
                                   "`project summary init` without --from-published to start one")
    try:
        stored = json.loads(summary.git("-C", str(root), "show", f"{found.ref}:{found.path}"))
    except ValueError as error:
        raise summary.SummaryError(f"{found.path} on {found.ref} is not JSON: {error}") from error
    summary.write_summary(Path(arguments.summary), stored)
    when = datetime.datetime.fromtimestamp(found.when, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"wrote {arguments.summary}: the summary of {arguments.repo}#{arguments.pr} at "
          f"{found.path.split('/')[-2][:9]}, published {when}, from {found.ref}")
    if found.path.endswith(summary.LEGACY_SUMMARY_FILE):
        print(f"an older release stored it as {summary.LEGACY_SUMMARY_FILE}; `project summary publish` stores it as "
              "summary.json, which the site reads")
    print(f"`project summary refresh --summary {arguments.summary}` brings it up to the pull request's current head")


def run_summary(arguments: argparse.Namespace) -> int:
    if arguments.summary_command == "init":
        if arguments.from_published:
            init_from_published(arguments)
        elif arguments.remote or arguments.head or arguments.checkout:
            raise UsageError("--remote, --head, and --checkout choose a published summary; pass them with "
                             "--from-published")
        else:
            summary.init(arguments.repo, arguments.pr, arguments.summary, arguments.diff)
    elif arguments.summary_command == "refresh":
        summary.refresh(arguments.summary, arguments.diff)
    else:
        # Paths are read from where the command runs, and git runs in the checkout.
        summary_path = Path(arguments.summary).resolve()
        diff_path = Path(arguments.diff).resolve() if arguments.diff else None
        checkout = arguments.checkout or Path.cwd()
        if not checkout.is_dir():
            raise UsageError(f"--checkout {checkout} is not a directory")
        pr = summary.summary_pr(json.loads(summary_path.read_text(encoding="utf-8")))
        if arguments.pr is not None and int(pr["number"]) != arguments.pr:
            raise UsageError(f"the summary is of #{pr['number']}, not of #{arguments.pr}, which --pr names")
        site, reason = (None, "--local asked for a local preview") if arguments.local \
            else summary.push_decision(pr["repo"])
        handoff = os.environ.get(summary.HANDOFF)
        if handoff and site is not None:
            with contextlib.chdir(checkout):
                summary.hand_off(summary_path, Path(handoff).resolve(), arguments.remote, diff_path)
            return 0
        with contextlib.chdir(checkout):
            summary.publish(
                summary_path,
                arguments.remote,
                send_dispatch=not arguments.no_dispatch,
                diff_path=diff_path,
                push=site is not None,
                reason=reason,
            )
        current = summary.current_head(pr["repo"], pr["number"]) if site is not None else None
        # A summary kept in this checkout has no page on GitHub to link, and an earlier head's summary, which a
        # late publish can push after the next head's, must not take the link from it.
        if site is not None and current not in (None, pr["head"]):
            print(f"left the links on {pr['repo']}#{pr['number']} alone, because its head is {current[:7]} now, "
                  f"not {str(pr['head'])[:7]}")
        elif site is not None:
            print(summary.comment_summary(pr["repo"], pr["number"], pr["head"], site=site))
            if arguments.no_describe:
                print("left the description alone, as --no-describe asked")
            else:
                print(summary.describe_summary(pr["repo"], pr["number"], pr["head"], site))
    return 0


# The `project check` problems that keep a plan off the site: a plan that does
# not load, a top-level directory with no lowercase readme.md, and an entry
# point spelled README.md, which is read as a page rather than a project.
SKIPPED_PLAN_ISSUES = {"invalid-project", "missing-plan", "wrong-entry-case"}


def site_projects(root: Path) -> tuple[list, Path]:
    """The repository's projects for the site, without the plans that are broken, and its projects directory.

    A broken plan should cost only its own place on the site, not the other
    projects or the deploy that also carries the README, the docs, and the
    summaries, so each one is skipped with a warning that names it. The
    projects directory is the configured one even when the checkout lacks
    it, since a pull request can propose the repository's first plan.
    """
    store = ProjectStore(root, root, configured_projects_dir(root))
    if not store.projects_dir.is_dir():
        return [], store.projects_dir
    projects, _ = store.readable_projects()
    for issue in store.check(instructions_enabled=False):
        if issue.code in SKIPPED_PLAN_ISSUES:
            print(f"::warning title=Project skipped::{issue.path}: {issue.message}", file=sys.stderr)
    return projects, store.projects_dir


def site_repo(root: Path) -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if repo:
        return repo
    try:
        return summary.repo_slug(summary.git("-C", str(root), "remote", "get-url", "origin"))
    except summary.SummaryError:
        return ""


def site_branch(root: Path) -> str:
    try:
        branch = summary.git("-C", str(root), "rev-parse", "--abbrev-ref", "HEAD")
    except summary.SummaryError:
        return "main"
    return branch if branch and branch != "HEAD" else "main"


def trunk_branch(root: Path) -> str:
    """The repository's default branch: origin's recorded HEAD, else the checked-out branch.

    A deploy checks out the default branch, which may not record origin's HEAD,
    while a local checkout records it but may sit on any branch.
    """
    try:
        head = summary.git("-C", str(root), "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    except summary.SummaryError:
        return site_branch(root)
    return head.split("/", 1)[1] if "/" in head else head


def build_checkout(root: Path, out: Path, summaries: Optional[Path], base: str, repo: str,
                   artifacts: dict | None = None) -> str:
    """Build the site from a checkout, and summarize what it holds."""
    projects, projects_dir = site_projects(root)

    # A stack is a fact on GitHub; when it cannot be asked, the review shows none.
    def base_pr(base_ref: str) -> Optional[int]:
        try:
            return summary.base_pr(repo, base_ref)
        except summary.SummaryError:
            return None

    # A pull request that cannot be asked about shows no review status, rather
    # than unreviewed, and keeps its branch in its file links.
    def pr_status(number: int) -> Optional[dict]:
        try:
            return summary.pr_status(repo, number)
        except summary.SummaryError:
            return None

    # Stacks GitHub cannot list come from base branches instead.
    def repo_stacks() -> Optional[tuple[list, int]]:
        try:
            return summary.repo_stacks(repo)
        except summary.SummaryError:
            return None

    entries, failures, proposed = site.build_site(
        out,
        summaries=summaries,
        artifacts=artifacts,
        repo_root=root,
        projects=projects,
        projects_dir=projects_dir,
        repo=repo,
        branch=site_branch(root),
        trunk=trunk_branch(root),
        base=base,
        lookup=base_pr if repo else None,
        status_lookup=pr_status if repo else None,
        counted=review.extra_reviewers(load_config(root).setting("review.reviewers")),
        stacks_lookup=repo_stacks if repo else None,
    )
    return (f"{len(projects)} projects, {len(proposed)} proposed project{'' if len(proposed) == 1 else 's'}, "
            f"{len(entries)} reviews, {len(failures)} reviews skipped")


def run_site_build(arguments: argparse.Namespace) -> int:
    root = Path(arguments.repo_root).resolve() if arguments.repo_root else discover_git_root(Path.cwd())
    repo = site_repo(root)
    if arguments.check_visibility:
        if not repo:
            raise summary.SummaryError("cannot check the site's visibility without knowing the repository")
        summary.require_private_site(repo)
    command = prepare_command(root, arguments)
    if command:
        run_prepare(root, command)
    summaries = Path(arguments.summaries) if arguments.summaries else None
    artifacts = artifact.read_saved(artifact.DirectoryReader(arguments.artifacts)) if arguments.artifacts else \
        artifact.read_refs(root, "origin")
    built = build_checkout(root, Path(arguments.out), summaries, arguments.base, repo, artifacts)
    print(f"wrote {arguments.out}/index.html: {built}")
    return 0


def run_site_serve(arguments: argparse.Namespace) -> int:
    from .site import serve

    root = Path(arguments.repo_root).resolve() if arguments.repo_root else discover_git_root(Path.cwd())
    repo = site_repo(root)
    base = "/" + arguments.base.strip("/") + "/" if arguments.base.strip("/") else "/"
    given = Path(arguments.summaries).resolve() if arguments.summaries else None
    published = serve.Summaries(root, arguments.remote) if given is None else None
    fetched = ""
    if published is not None and not arguments.no_fetch:
        fetched = published.fetch()
        if fetched:
            print(f"serving the summaries already fetched; {arguments.remote} has none to fetch: {fetched}",
                  file=sys.stderr)
    artifact_fetched = ""
    if not arguments.no_fetch:
        artifact_fetched = artifact.fetch(root, arguments.remote)
        if artifact_fetched:
            artifact.diagnostic(f"using cached artifacts: {artifact_fetched}")
    projects_dir = configured_projects_dir(root)
    watched = [root / "README.md", root / "docs"]
    if projects_dir is not None:
        watched.append(projects_dir if projects_dir.is_absolute() else root / projects_dir)
    if given is not None:
        watched.append(given)
    if arguments.artifacts is not None:
        watched.append(arguments.artifacts.resolve())

    def sources() -> tuple:
        files = serve.fingerprint([path for path in watched if path.exists()])
        return files, published.version() if published is not None else (), artifact.ref_versions(root, arguments.remote)

    def build(out: Path) -> str:
        # The build copies what it needs from the summaries, so they outlive it only as long as it runs.
        with tempfile.TemporaryDirectory(prefix="projector-summaries-") as extracted:
            summaries = published.extract(Path(extracted)) if published is not None else given
            # The build reports each page as a deploy log would; a server keeps only its one-line result.
            with contextlib.redirect_stdout(io.StringIO()):
                artifacts = artifact.read_refs(root, arguments.remote)
                if arguments.artifacts is not None:
                    preview = artifact.snapshot(arguments.artifacts)
                    preview.published_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    saved = artifacts.setdefault(preview.id, artifact.Saved())
                    saved.versions[preview.version] = preview
                    saved.latest, saved.preview = preview.version, True
                return build_checkout(root, out, summaries, base, repo, artifacts)

    command = prepare_command(root, arguments)
    site_state = serve.Site(build, sources, (lambda: run_prepare(root, command)) if command else None)
    try:
        print(f"built the site: {site_state.refresh(force=True)}")
        server = serve.ThreadingHTTPServer(
            (arguments.host, arguments.port), serve.handler(site_state, base, serve.allowed_hosts(arguments.host))
        )
    except BaseException:
        site_state.close()
        raise
    host, port = server.server_address[:2]
    shown = f"[{host}]" if ":" in host else host
    if arguments.host not in serve.LOOPBACK:
        print(f"listening on {arguments.host}: anyone who can reach it can read this repository's site",
              file=sys.stderr)
    # A terminal closing or a process manager stopping the server must clean up
    # as Ctrl-C does, since the build holds the repository's docs and diffs.
    def interrupt(signum, frame) -> None:
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), interrupt)
    stop = threading.Event()
    # Everything after the handlers runs inside the cleanup, and the address is
    # announced last, so a signal sent as soon as it appears is always caught.
    try:
        if not arguments.no_watch:
            report = lambda message: print(message, flush=True)
            threading.Thread(target=serve.watch, args=(site_state, stop, 1.0, report), daemon=True).start()
            # A publish from another checkout reaches a Pages site through its
            # deploy; here it arrives with the next fetch, which the watch sees.
            if published is not None and not arguments.no_fetch:
                threading.Thread(target=serve.keep_fetching, daemon=True,
                                 args=(published.fetch_quietly, stop, serve.FETCH_INTERVAL, report, fetched)).start()
            if not arguments.no_fetch:
                threading.Thread(target=serve.keep_fetching, daemon=True,
                                 args=(lambda: artifact.fetch(root, arguments.remote, prompt=False), stop,
                                       serve.FETCH_INTERVAL, report, artifact_fetched)).start()
        print(f"serving http://{shown}:{port}{base}; press Ctrl-C to stop", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
        site_state.close()
    return 0


def run_site(arguments: argparse.Namespace) -> int:
    command = arguments.site_command
    if command == "build":
        return run_site_build(arguments)
    elif command == "serve":
        return run_site_serve(arguments)
    elif command == "page":
        data = json.loads(Path(arguments.summary).read_text(encoding="utf-8"))
        diff = Path(arguments.diff).read_text(encoding="utf-8") if arguments.diff else None
        payload = site.build_page(data, Path(arguments.out), diff=diff, at_head=arguments.at_head)
        counts = payload["stats"]
        print(
            f"wrote {arguments.out}/index.html: {len(data['groups'])} groups, "
            f"{counts['files']} files, +{counts['adds']} -{counts['dels']}"
        )
    elif command == "status":
        url, reason = summary.hosting(arguments.repo)
        if url is None:
            print(f"not hosted: {reason}")
            return NOT_HOSTED
        print(summary.review_page(url, arguments.pr) if arguments.pr else url)
    else:
        root = discover_git_root(Path.cwd())
        text = site_workflow_text(root, arguments.action_ref, arguments.branch)
        if not arguments.write:
            print(text, end="")
            return 0
        result = write_site_workflow(root, text, force=arguments.force)
        if result.action == "kept":
            print(f"project: {result.note}", file=sys.stderr)
            return 1
        print(f"wrote {root / WORKFLOW_PATH}; commit it to the default branch, where GitHub runs dispatched workflows")
    return 0


def site_projects_dir(root: Path) -> Optional[str]:
    """The configured projects directory as the site workflow names it, if it is inside the checkout."""
    projects_dir = configured_projects_dir(root)
    return projects_dir.as_posix() if projects_dir is not None and not projects_dir.is_absolute() else None


def site_workflow_text(root: Path, action_ref: str, branch: Optional[str] = None) -> str:
    return summary.workflow_text(action_ref, branch or summary.default_branch(root=root), site_projects_dir(root))


def write_site_workflow(root: Path, text: str, force: bool = False) -> FileAction:
    """Write the site workflow, updating one Projector wrote but keeping one edited by hand,
    such as a workflow that sets up a toolchain for site.prepare, unless `force` replaces it."""
    path = root / WORKFLOW_PATH
    if path.is_file():
        current = path.read_text(encoding="utf-8")
        if current == text:
            return FileAction(WORKFLOW_PATH, "unchanged")
        if not force and not summary.generated_workflow(current, site_projects_dir(root)):
            return FileAction(
                WORKFLOW_PATH,
                "kept",
                f"{WORKFLOW_PATH} has changes Projector did not write, so it was left alone; compare it with "
                "`project site workflow`, or replace it with `project site workflow --write --force`",
            )
    action = "updated" if path.exists() else "created"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return FileAction(
        WORKFLOW_PATH,
        action,
        f"commit {WORKFLOW_PATH} to the default branch through a pull request; GitHub runs the site "
        "workflow only from there",
    )


def site_workflow_issues(root: Path) -> list[Issue]:
    """A warning while the site workflow is an earlier shape Projector wrote,
    which `project init` rewrites, or `project site workflow --write` where
    `site.enabled = false` keeps `init` away from it. A workflow edited by hand
    gets none, since Projector cannot tell what its owner meant."""
    path = root / WORKFLOW_PATH
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    if summary.workflow_shape(text, site_projects_dir(root)) != "earlier":
        return []
    return [Issue("site-workflow-outdated", WORKFLOW_PATH,
                  "the site workflow is an earlier shape and does not deploy when a pull request closes "
                  "(run 'project init' or 'project site workflow --write' to refresh it)", "warning")]


def ios_app_issues(root: Path) -> list[Issue]:
    """A warning while shared `<app> Development` schemes build several apps and `ios.app` names none, since
    `project ios crashes` and `logs` refuse to choose once two of those apps have kept builds."""
    if load_config(root).setting("ios.app") is not None:
        return []
    apps = ios.development_apps(root)
    if len(apps) < 2:
        return []
    return [Issue("ios-app-unset", CONFIG_NAME,
                  f"Development schemes build {', '.join(apps)}, and ios.app names none of them, so `project ios "
                  "crashes` and `logs` refuse to choose once two have kept builds (run 'project config set ios.app "
                  "<app>' with the app to build by default)", "warning")]


class NotOnGitHub(ProjectorError):
    """The checkout's origin is not a GitHub repository, so it has no Pages site to set up."""


def other_pages_deployers(root: Path) -> list[str]:
    """Workflows in the checkout, other than Projector's, that deploy a GitHub Pages site."""
    folder = root / ".github" / "workflows"
    ours = {Path(WORKFLOW_PATH).name, *(Path(path).name for path in summary.LEGACY_WORKFLOW_PATHS)}
    found = []
    for path in sorted(folder.glob("*.y*ml")) if folder.is_dir() else []:
        if path.name not in ours and "actions/deploy-pages" in path.read_text(encoding="utf-8", errors="replace"):
            found.append(path.relative_to(root).as_posix())
    return found


def site_address(value: str) -> str:
    """The address `init --url` names, as scheme://host/, assuming https:// when it names no scheme.

    It is a custom domain for the Pages site, so it has no path, port, or credentials,
    and its host is dot-separated labels of letters, digits, and hyphens, which
    also keeps it safe to print unquoted in a command for an admin.
    """
    parsed = urlparse(value.strip() if "://" in value else f"https://{value.strip()}")
    try:
        port = parsed.port
    except ValueError:
        port = -1
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (parsed.scheme not in ("http", "https") or not re.fullmatch(rf"(?:{label}\.)+{label}", parsed.hostname or "")
            or port is not None or parsed.username or parsed.password or parsed.path.strip("/") or parsed.params
            or parsed.query or parsed.fragment):
        raise UsageError(f"--url must be a custom domain's address, such as https://projects.example.com, not {value!r}")
    return f"{parsed.scheme}://{parsed.hostname}/"


def init_site(root: Path, action_ref: str, takeover: bool = False, url: str = "") -> tuple[dict, FileAction]:
    """Set up the Projector site: its Pages site first, then the workflow that deploys to it.

    A private repository whose site `init` cannot make private gets no
    workflow. When the Pages changes need an admin, the workflow is written
    beside the commands the admin runs and rides on the `NeedsAdmin` raised,
    because its deploy step refuses a private repository's public site, so
    it cannot publish before the admin is done.
    Without `takeover`, a repository that already deploys its own Pages site,
    from a branch or from another workflow, keeps it. With `url`, the site is
    served at that custom domain, and the repository's website links to it
    even when it linked somewhere else.
    """
    try:
        repo = summary.repo_slug(summary.git("-C", str(root), "remote", "get-url", "origin"))
    except summary.SummaryError:
        repo = ""
    if not repo:
        raise NotOnGitHub("origin is not a GitHub repository to set up Pages on")
    deployers = other_pages_deployers(root)
    if deployers and not takeover:
        raise summary.SummaryError(f"{', '.join(deployers)} already deploys a GitHub Pages site; pass --site to "
                                    "add the Projector site's workflow beside it")
    if shutil.which("gh") is None:
        raise summary.SummaryError("the gh CLI is not installed, and setting up Pages needs it")
    details = json.loads(summary.gh("api", f"repos/{repo}"))
    # Only an admin can change Pages or the website link. The workflow needs no
    # admin to propose, so a non-admin gets it either way.
    admin = bool((details.get("permissions") or {}).get("admin"))
    current = (details.get("homepage") or "").strip()
    try:
        pages = summary.enable_pages(repo, admin, takeover, url)
    except summary.NeedsAdmin as error:
        # The admin links the website in the same visit, as init would. Only
        # --url names the address up front: making a site private moves it to
        # a subdomain of its own, so otherwise the command reads it back.
        if not current or (url and not summary.same_link(current, url)):
            error.commands.append(summary.homepage_command(repo, url))
        error.workflow = write_site_workflow(root, site_workflow_text(root, action_ref))
        raise
    # The website link is a convenience; failing to set it must not cost the workflow.
    try:
        pages["website"], note = summary.set_homepage(
            repo, pages["url"], current, admin, replace=bool(url)
        ) if pages["url"] else ("unchanged", "")
    except summary.SummaryError as error:
        pages["website"], note = "kept", f"could not link the repository's website to the site: {error}"
    if note:
        print(f"project: {note}", file=sys.stderr)
    return pages, write_site_workflow(root, site_workflow_text(root, action_ref))


def site_enabled(root: Path) -> bool:
    """`site.enabled` from configuration; unset means `init` sets the site up."""

    return load_config(root).setting("site.enabled") is not False


def publish_rule_enabled(root: Path) -> bool:
    """`review.publish_rule` from configuration; unset means `init` adds the rules."""

    return load_config(root).setting("review.publish_rule") is not False


REQUIRE_QUESTION = "Does this repository rely on Projector alone to sign off pull requests before merge? [y/N] "


def init_required_check(arguments: argparse.Namespace, root: Path, files: list[FileAction]) -> None:
    """`init`'s setup of the required review check, as docs/projects/review-on-ready/readme.md § 2.5 describes,
    adding the label workflow to `files`. It acts only in a repository whose origin is on GitHub, asks only at a
    terminal while `review.require_check` is unset and the default branch does not require the check yet, never
    removes anything, and writes nothing else when GitHub refuses the ruleset."""
    answer = arguments.require_review
    try:
        repo = review.origin_repo(root)
    except review.ReviewError:
        if answer:
            raise InitError("--require-review sets up a GitHub repository's ruleset, and this checkout has no "
                            "origin on GitHub", files) from None
        return
    config = load_config(root)
    recorded = config.get("review.require_check")
    if answer is False or answer is None and recorded is False:
        if answer is False and recorded is not False:
            record_required_check(root, False)
        return
    if answer is None and recorded is None and not sys.stdin.isatty():
        # Without a person to ask, an unanswered question changes nothing.
        return
    try:
        required = review.requires_check(repo, review.default_branch(repo))
    except review.ReviewError as error:
        if answer is None and recorded is None:
            # Nobody asked for the check, so a GitHub that cannot be read only skips the question.
            print(f"project: did not ask whether {repo} requires a Projector review before merge, because its "
                  f"default branch's rules could not be read: {error}; run `project init --require-review` to set "
                  "the check up", file=sys.stderr)
            return
        raise InitError(f"could not read the rules of {repo}'s default branch: {error}", files) from error
    if answer is None and recorded is None and not required:
        print(REQUIRE_QUESTION, end="", file=sys.stderr, flush=True)
        if sys.stdin.readline().strip().lower() not in ("y", "yes"):
            record_required_check(root, False)
            return
        answer = True
    if not required:
        try:
            review.create_ruleset(repo)
        except review.ReviewError as error:
            raise InitError(f"could not create the {review.RULESET_NAME} ruleset on {repo}: {error}; creating a "
                            "ruleset takes admin access, and a private repository needs a paid plan for rulesets, so "
                            f"an admin of {repo} can run `project init --require-review`", files) from error
        print(f"project: created the {review.RULESET_NAME} ruleset, which requires {review.REVIEW_CONTEXT} on "
              f"{repo}'s default branch", file=sys.stderr)
        username = config.get("review.username")
        try:
            reviewer = review.reviewer_login(None, username if isinstance(username, str) else None,
                                             review.authenticated_login())
            also = review.extra_reviewers(config.get("review.reviewers"))
            for posted in review.backfill_statuses(repo, reviewer, also):
                print(f"project: posted {review.REVIEW_CONTEXT} success on #{posted['number']} at "
                      f"{posted['sha'][:7]}, which a review already signed off", file=sys.stderr)
        except review.ReviewError as error:
            # The ruleset is in place, and a rerun finds the check required and posts nothing, so say what to do.
            print(f"project: could not post {review.REVIEW_CONTEXT} on the open pull requests a review already "
                  f"signed off: {error}; review each one that should merge again, with `project review setup "
                  "<number> --rereview` and then `project review publish`, which posts the status", file=sys.stderr)
    if config.get("review.labels") is not False:
        files.append(write_clean_workflow(root))
    if answer and recorded is not True:
        record_required_check(root, True)


def init_labels(root: Path) -> None:
    """`init`'s update of the review labels on a repository whose origin is on GitHub, as `review.sync_labels`
    makes it, so a repository gets a label color a later release chose. Unless `review.labels` is `false`. The
    labels only show a review, so GitHub refusing them is a warning."""
    if load_config(root).get("review.labels") is False:
        return
    try:
        repo = review.origin_repo(root)
    except review.ReviewError:
        return
    try:
        changes = review.sync_labels(repo)
    except review.ReviewError as error:
        print(f"project: left {repo}'s review labels as they were: {error}", file=sys.stderr)
        return
    for change in changes:
        print(f"project: {change} on {repo}", file=sys.stderr)


def record_setting(root: Path, key: str, value: object) -> None:
    """Write an answer `init` records to the repository's `.projector.toml`, and say so."""
    change = write_value(root / CONFIG_NAME, key, value)
    print(f"project: {change.action} {key} = {format_value(value)} in {change.path}", file=sys.stderr)


def record_required_check(root: Path, value: bool) -> None:
    record_setting(root, "review.require_check", value)


CI_REVIEW_QUESTION = "Review this repository's pull requests in GitHub Actions? [y/N] "
CI_REVIEWER = headless.WORKFLOW_LOGIN


def init_ci_review(arguments: argparse.Namespace, root: Path, files: list[FileAction]) -> None:
    """`init`'s setup of CI review, as docs/projects/review-in-ci/readme.md § 2.10 describes: it acts only in a
    repository whose origin is on GitHub, asks only at a terminal while `review.ci` is unset, and once the answer
    is yes writes the workflow, records the settings, and sets the credential secrets, refreshing the workflow
    on every later run."""
    answer = arguments.ci_review
    try:
        repo = review.origin_repo(root)
    except review.ReviewError:
        if answer:
            raise InitError("--ci-review writes a GitHub Actions workflow, and this checkout has no origin on GitHub",
                            files) from None
        return
    config = load_config(root)
    recorded = config.get("review.ci")
    if answer is False or answer is None and recorded is False:
        if answer is False and recorded is not False:
            record_setting(root, "review.ci", False)
        return
    if answer is None and recorded is None:
        # Without a person to ask, an unanswered question changes nothing.
        if not sys.stdin.isatty():
            return
        print(CI_REVIEW_QUESTION, end="", file=sys.stderr, flush=True)
        if sys.stdin.readline().strip().lower() not in ("y", "yes"):
            record_setting(root, "review.ci", False)
            return
    agents = ci.parse_agents(arguments.ci_agents or config.get("review.ci_agents") or "claude")
    runs_on = ci_runs_on(config, arguments.ci_runs_on)
    credential = ci_credential(config, arguments.ci_credential)
    effort = ci_effort(config, arguments.ci_effort, agents)
    try:
        slug, app = ci_app(config, arguments.ci_app)
    except UsageError as error:
        if arguments.ci_app:
            raise InitError(str(error), files) from None
        # A refresh needs GitHub only for an app recorded without its ID, and like init's other GitHub calls it
        # warns and goes on rather than failing init.
        print(f"project: {error}; left the CI review as it is, and `project init --ci-app "
              f"{config.get('review.ci_app')}` records the app's ID so a refresh needs no lookup", file=sys.stderr)
        return
    files.append(write_ci_workflow(root, ci.workflow_text(arguments.action_ref, agents, app, runs_on, credential,
                                                         effort)))
    if recorded is not True:
        record_setting(root, "review.ci", True)
    if config.get("review.ci_agents") != ci.format_agents(agents):
        record_setting(root, "review.ci_agents", ci.format_agents(agents))
    if runs_on and config.get("review.ci_runs_on") != ci.format_runs_on(runs_on):
        record_setting(root, "review.ci_runs_on", ci.format_runs_on(runs_on))
    if credential and config.get("review.ci_credential") != credential:
        record_setting(root, "review.ci_credential", credential)
    if effort and config.get("review.ci_effort") != effort:
        record_setting(root, "review.ci_effort", effort)
    if slug and config.get("review.ci_app") != slug:
        record_setting(root, "review.ci_app", slug)
    if isinstance(app, int) and config.get("review.ci_app_id") != app:
        record_setting(root, "review.ci_app_id", app)
    elif app == ci.HOSTED_APP and config.get("review.ci_app_id") is not None:
        # The hosted app needs no ID, so one left from a self-managed app would only mislead a reader.
        change = unset_value(root / CONFIG_NAME, "review.ci_app_id")
        print(f"project: {change.action} review.ci_app_id in {change.path}", file=sys.stderr)
    # An app replaces github-actions[bot], so a workflow posting with its own token no longer counts as a reviewer.
    reviewer = ci.HOSTED_LOGIN if slug == ci.HOSTED_APP else f"{slug}[bot]" if slug else CI_REVIEWER
    listed = review.extra_reviewers(config.get("review.reviewers"))
    kept = [login for login in listed if not (slug and login.lower() == CI_REVIEWER)]
    if reviewer.lower() not in {login.lower() for login in kept}:
        kept.append(reviewer)
    if kept != list(listed):
        record_setting(root, "review.reviewers", ", ".join(kept))
    if slug == ci.HOSTED_APP:
        print(f"project: the reviews post as {ci.HOSTED_LOGIN} with a token the hosted service mints for each job, "
              f"so no key secret is set; install its GitHub App on {repo}, and subscribe with "
              "`project hosted subscribe`", file=sys.stderr)
    set_ci_secrets(repo, agents, credential, None if slug == ci.HOSTED_APP else slug)
    site, why = summary.push_decision(repo)
    if site is None:
        print(f"project: CI reviews publish no summaries until the site is set up, because {why}", file=sys.stderr)
    if config.get("review.gate") and not ci.hosted(runs_on):
        print("project: CI reviews run review.gate on your runner, so install every tool the gate runs there",
              file=sys.stderr)
    elif config.get("review.gate"):
        print("project: CI reviews run review.gate on a hosted runner; for a step the runner cannot run, give the "
              "workflow's review step a config input with an `[override.50.review]` table that sets a gate it can "
              "run", file=sys.stderr)


def write_ci_workflow(root: Path, text: str) -> FileAction:
    """Write the CI review workflow, replacing one `init` wrote that nobody edited but keeping one edited by
    hand."""
    path = root / ci.WORKFLOW_PATH
    action = "created"
    if path.is_file():
        current = path.read_text(encoding="utf-8")
        if current == text:
            return FileAction(ci.WORKFLOW_PATH, "unchanged")
        if not ci.unedited(current):
            return FileAction(ci.WORKFLOW_PATH, "kept",
                              f"{ci.WORKFLOW_PATH} has changes Projector did not write, so it was left alone; compare "
                              f"it with `project review ci-workflow | diff -u {ci.WORKFLOW_PATH} -`")
        action = "updated"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return FileAction(ci.WORKFLOW_PATH, action,
                      f"commit {ci.WORKFLOW_PATH} and .projector.toml through a pull request, which is the first one "
                      "the workflow reviews; readers count its verdicts once review.reviewers reaches the default "
                      "branch")


def run_interactive(argv: list[str], source: Optional[Path] = None) -> int:
    """Run `argv` with the terminal as its input, or the file `source`, so a secret it reads never passes through
    Projector or a command line."""
    if source is None:
        return subprocess.call(argv)
    with source.open("rb") as handle:
        return subprocess.call(argv, stdin=handle)


def ci_app(config: Config, flag: Optional[str]) -> tuple[Optional[str], Optional[int | str]]:
    """The slug and ID of the app the CI reviews post as, or `ci.HOSTED_APP` twice for the hosted service's app,
    which needs no ID. The app `flag` names is looked up on GitHub, which refuses one it does not show publicly.
    Otherwise the recorded `review.ci_app` comes with the `review.ci_app_id` init recorded beside it, so a refresh
    needs no network; only a slug recorded without its ID is looked up."""
    slug = flag or config.get("review.ci_app")
    if slug == ci.HOSTED_APP:
        return slug, slug
    if flag:
        return flag, app_id(flag)
    if not slug:
        return None, None
    recorded = config.get("review.ci_app_id")
    return slug, recorded if recorded is not None else app_id(slug)


def ci_runs_on(config: Config, flag: Optional[str]) -> Optional[list[str]]:
    """The labels of the runners the CI reviews run on, from `flag`, then `review.ci_runs_on`, or None for a
    GitHub-hosted runner."""
    text = flag if flag is not None else config.get("review.ci_runs_on")
    return None if text is None else ci.parse_runs_on(text)


def ci_credential(config: Config, flag: Optional[str]) -> Optional[str]:
    """The kind of credential the CI reviews read, from `flag`, then `review.ci_credential`, or None for each
    agent's default kind."""
    kind = flag or config.get("review.ci_credential")
    if kind is not None and kind not in ci.KINDS:
        raise UsageError(f"review.ci_credential must be {', '.join(ci.KINDS)}; got {kind!r}")
    return kind


def ci_effort(config: Config, flag: Optional[str], agents: dict[str, str]) -> Optional[str]:
    """The reasoning effort every CI review agent runs at, from `flag`, then `review.ci_effort`, or None for the
    action's default."""
    text = flag if flag is not None else config.get("review.ci_effort")
    return None if text is None else ci.parse_effort(text, agents)


def app_id(slug: str) -> int:
    """The ID of the public GitHub App `slug` names. GitHub answers this only for a public app, and only a public
    app installs on an account other than its owner's."""
    try:
        found = summary.gh_lookup("api", f"apps/{slug}", "--jq", ".id")
    except summary.SummaryError as error:
        raise UsageError(f"could not look up the GitHub App {slug}: {error}") from error
    if not (found or "").strip().isdigit():
        raise UsageError(f"GitHub has no public app named {slug}; make the app public in its settings, under "
                         "Advanced, so it can be installed on this repository's account")
    return int(found.strip())


def set_app_key(repo: str, slug: str, listed: set[str]) -> None:
    """Report the app's private key secret, and at a terminal have `gh` set it from the key file GitHub
    downloaded, whose path is not secret."""
    command = f"gh secret set {ci.APP_KEY} --repo {repo} < <key file>"
    if ci.APP_KEY in listed:
        print(f"project: {ci.APP_KEY} is set for the {slug} app", file=sys.stderr)
        return
    if not sys.stdin.isatty():
        print(f"project: posting as {slug} needs its private key as {ci.APP_KEY}; generate one in the app's "
              f"settings and run `{command}`", file=sys.stderr)
        return
    print(f"project: posting as {slug} needs its private key; generate one in the app's settings, then give the "
          "path of the .pem file GitHub downloaded: ", end="", file=sys.stderr, flush=True)
    source = Path(sys.stdin.readline().strip()).expanduser()
    if not source.is_file():
        print(f"project: {source} is not a file; run `{command}` once you have the key", file=sys.stderr)
    elif run_interactive(["gh", "secret", "set", ci.APP_KEY, "--repo", repo], source):
        print(f"project: could not set {ci.APP_KEY}; setting a secret takes admin access, so an admin of {repo} "
              f"can run `{command}`", file=sys.stderr)
    else:
        print(f"project: set {ci.APP_KEY}; delete {source} now that the secret holds it", file=sys.stderr)


def shared_secrets(repo: str) -> set[str]:
    """The names of the organization secrets that `repo`'s workflows can read, which `gh secret list --repo`
    leaves out. A repository a person owns has none, and an account that may not read them finds none, so a
    failure reads as none rather than stopping `init`."""
    try:
        return set(summary.gh("api", f"repos/{repo}/actions/organization-secrets", "--paginate", "--jq",
                              ".secrets[].name").split())
    except summary.SummaryError:
        return set()


def set_ci_secrets(repo: str, agents: dict[str, str], kind: Optional[str], app: Optional[str] = None) -> None:
    """Report each agent's credential secret, and the app's private key when `app` names one, and at a terminal
    have `gh` set a missing one, so the workflow can start the agent and post as the app. A `runner` kind sets
    no credential secret, and says what each agent needs on the runner instead."""
    if kind == ci.RUNNER:
        for agent in agents:
            print(f"project: the {agent} review reads its credential from your runner: {ci.ON_RUNNER[agent]}",
                  file=sys.stderr)
        if not app:
            return
        agents = {}
    wanted = {agent: ci.CREDENTIALS[agent][kind or ci.DEFAULT_KIND[agent]] for agent in agents}
    commands = [f"gh secret set {name} --repo {repo}" for name in wanted.values()]
    if app:
        commands.append(f"gh secret set {ci.APP_KEY} --repo {repo} < <key file>")
    try:
        listed = {found["name"] for found in json.loads(summary.gh("secret", "list", "--repo", repo, "--json", "name"))}
    except (summary.SummaryError, ValueError) as error:
        print(f"project: could not list {repo}'s secrets: {error}; setting a secret takes admin access, so an admin "
              f"of {repo} can run {', '.join(f'`{c}`' for c in commands)}", file=sys.stderr)
        return
    # A workflow reads a repository secret in place of an organization secret of the same name, so both count as
    # set, and a repository copy hides the organization's.
    shared = shared_secrets(repo)
    read = {secret for agent in wanted for secret in ci.CREDENTIALS[agent].values()} | ({ci.APP_KEY} if app else set())
    for name in sorted(listed & shared & read):
        print(f"project: {name} is set for {repo} and by its organization, and the workflow reads {repo}'s; run "
              f"`gh secret delete {name} --repo {repo}` to use the organization's", file=sys.stderr)
    for agent, name in wanted.items():
        present = [secret for secret in ci.CREDENTIALS[agent].values() if secret in listed | shared]
        command = f"gh secret set {name} --repo {repo}"
        if len(present) > 1:
            print(f"project: both {' and '.join(present)} are set, so the {agent} review refuses to start; delete "
                  "the one you do not mean to use", file=sys.stderr)
        elif present:
            source = "" if present[0] in listed else " by the organization"
            print(f"project: {present[0]} is set for the {agent} review{source}", file=sys.stderr)
        elif not sys.stdin.isatty():
            print(f"project: the {agent} review needs {name}; {ci.WHERE[name]}, with `{command}`", file=sys.stderr)
        else:
            source = None
            if name == "CODEX_AUTH_JSON":
                source = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "auth.json"
                print(f"project: a ChatGPT login goes stale on a hosted runner, which throws away the tokens Codex "
                      f"refreshes; set {source} as {name} anyway? [y/N] ", end="", file=sys.stderr, flush=True)
                if sys.stdin.readline().strip().lower() not in ("y", "yes"):
                    print(f"project: left {name} unset; run `{command}` when you want it", file=sys.stderr)
                    continue
            else:
                print(f"project: the {agent} review needs {name}: {ci.WHERE[name]}", file=sys.stderr)
            if run_interactive(["gh", "secret", "set", name, "--repo", repo], source):
                print(f"project: could not set {name}; setting a secret takes admin access, so an admin of {repo} "
                      f"can run `{command}`", file=sys.stderr)
    if app:
        set_app_key(repo, app, listed | shared)


def write_clean_workflow(root: Path) -> FileAction:
    """Write the workflow that takes `clean` off a pushed pull request, replacing one an earlier release wrote
    but keeping one edited by hand."""
    path = root / review.CLEAN_WORKFLOW_PATH
    text = review.clean_workflow_text()
    action = "created"
    if path.is_file():
        current = path.read_text(encoding="utf-8")
        if current == text:
            return FileAction(review.CLEAN_WORKFLOW_PATH, "unchanged")
        if not review.is_earlier_clean_workflow(current):
            return FileAction(review.CLEAN_WORKFLOW_PATH, "kept",
                              f"{review.CLEAN_WORKFLOW_PATH} has changes Projector did not write, so it was left "
                              "alone; Projector's current workflow differs from it, so compare the two with "
                              f"`project review workflow | diff -u {review.CLEAN_WORKFLOW_PATH} -`, and adopt "
                              f"Projector's with `project review workflow > {review.CLEAN_WORKFLOW_PATH}`")
        action = "updated"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return FileAction(review.CLEAN_WORKFLOW_PATH, action,
                      f"commit {review.CLEAN_WORKFLOW_PATH} to the default branch through a pull request; GitHub "
                      "runs the workflow only from there")


def publish_rule_mode(arguments: argparse.Namespace, start: Path) -> Optional[str]:
    """Whether `init` adds Projector's permission rules ("add"), only reports them ("report"), or leaves them
    (None).

    The rules exempt Projector's commands from each host's automatic approval in
    the person's own settings, so `init` adds them only when a person runs it at a
    terminal or names --publish-rule; an agent refreshing the instructions gets
    a note instead. Configuration can only turn them off.
    """

    if arguments.publish_rule is not None:
        return "add" if arguments.publish_rule else None
    if publish_rule_enabled(start):
        return "add" if sys.stdin.isatty() else "report"
    return None


def init_permissions_only(arguments: argparse.Namespace) -> int:
    """`init` outside a Git repository: set up the user's permission rules, which belong to no repository."""

    if arguments.site or arguments.url:
        raise UsageError("--site and --url set up a repository's site; run `project init` inside that repository")
    if arguments.require_review is not None:
        flag = "--require-review" if arguments.require_review else "--no-require-review"
        raise UsageError(f"{flag} answers for a repository; run `project init` inside that repository")
    publish_rule = publish_rule_mode(arguments, Path.cwd())
    files = allow_commands(apply=publish_rule == "add") if publish_rule else []
    emit_files(files, arguments.json_output, readme=False)
    # Said from what was written, because an agent relays this line: a rule
    # only reported is a rule the next publish still lacks.
    kept = sum(entry.action == "kept" for entry in files)
    if not files:
        done = "did nothing, because the permission rules are off"
    elif kept == len(files):
        done = "added no permission rules and only reported what is missing, above"
    elif kept:
        done = "set up some of the permission rules and reported the rest, above"
    else:
        done = "set up only the permission rules"
    print(f"project: not inside a Git repository, so init {done}; run `project init` inside a repository to "
          "adopt the project convention there", file=sys.stderr)
    return 0


def emit_site(pages: dict) -> None:
    print(f"{pages['pages']} GitHub Pages site {pages['url']}")
    if pages["visibility"] == "updated":
        print("updated GitHub Pages visibility: private")
    if pages["website"] == "updated":
        print(f"updated repository website {summary.homepage_url(pages['url'])}")


def show_help(topic: list[str]) -> int:
    """`help`: print the help of `project`, or of the command `topic` names, such as `["review", "publish"]`."""

    if not topic:
        parser().print_help()
        return 0
    # argparse prints the command's help and exits, or refuses a command that does not exist.
    parse([*topic, "--help"])
    return 0


def run(arguments: argparse.Namespace) -> int:
    if arguments.command == "version":
        if arguments.init_digests:
            print(json_text({"init": init_digests()}))
        else:
            print(Path(__file__).resolve().parent if arguments.package_dir else f"project {distribution_version()}")
        return 0
    if arguments.command == "help":
        return show_help(arguments.topic)
    if arguments.command == "config":
        return run_config(arguments)
    if arguments.command == "upgrade":
        return run_upgrade(arguments.target, arguments.force)
    if arguments.command == "artifact":
        return artifact.run(arguments)
    if arguments.command == "summary":
        return run_summary(arguments)
    if arguments.command == "site":
        return run_site(arguments)
    if arguments.command == "review":
        return run_review(arguments)
    if arguments.command == "inbox":
        return run_inbox(arguments)
    if arguments.command == "console":
        return run_console()
    if arguments.command == "ios":
        return run_ios(arguments)
    if arguments.command == "watch":
        return run_watch(arguments)
    if arguments.command == "agent":
        return run_agent(arguments)
    if arguments.command == "worktree":
        return run_worktree(arguments)
    if arguments.command == "preview":
        return run_preview(arguments)
    if arguments.command == "hosted":
        return run_hosted(arguments)

    # Resolved once and passed down, so configuration and the store agree on
    # the repository without asking git for it twice.
    try:
        root = arguments.root.resolve() if arguments.root else discover_git_root(Path.cwd())
    except EnvironmentError:
        if arguments.command != "init":
            raise
        return init_permissions_only(arguments)
    projects_dir = arguments.projects_dir
    if projects_dir is None:
        projects_dir = configured_projects_dir(root)

    store = ProjectStore(Path.cwd(), root, projects_dir, ios=instructions_ios(root))
    command = arguments.command

    if command == "init":
        # An explicit --site or --no-site wins over configuration; unset, the
        # site is set up when it can be and skipped with a note when it cannot.
        wanted = site_enabled(root) if arguments.site is None else arguments.site
        url = site_address(arguments.url) if arguments.url else ""
        if url and not wanted:
            raise UsageError("--url sets the site's address, but --no-site or site.enabled = false leaves the site "
                             "alone")
        publish_rule = publish_rule_mode(arguments, root)
        try:
            files = store.init(instructions_enabled(root))
            if publish_rule:
                files.extend(allow_commands(apply=publish_rule == "add"))
            pages = None
            if wanted:
                try:
                    pages, workflow = init_site(root, arguments.action_ref, takeover=bool(arguments.site), url=url)
                    files.append(workflow)
                except ProjectorError as error:
                    needs_admin = isinstance(error, summary.NeedsAdmin)
                    if needs_admin and error.workflow is not None:
                        files.append(error.workflow)
                    if arguments.site:
                        raise InitError(str(error), files) from error
                    reason = error.reason if needs_admin else str(error)
                    pages = {"skipped": reason, **({"admin_commands": error.commands} if needs_admin else {})}
                    # A repository with no GitHub origin has no site to miss.
                    if not isinstance(error, NotOnGitHub):
                        print(f"project: site not set up: {reason}; pass --no-site, or set site.enabled = false, "
                              "to stop setting it up", file=sys.stderr)
                    if needs_admin:
                        print(f"project: to finish setting it up, {error.steps()}", file=sys.stderr)
            init_required_check(arguments, root, files)
            init_ci_review(arguments, root, files)
            init_labels(root)
        except InitError as error:
            # Say what was written before saying what could not be.
            if not arguments.json_output:
                emit_files(error.files, False)
            raise
        emit_files(files, arguments.json_output, pages)
        if pages is not None and "skipped" not in pages and not arguments.json_output:
            emit_site(pages)
    elif command == "list":
        projects = store.projects()
        if arguments.status:
            projects = [project for project in projects if project.status == arguments.status]
        if arguments.priority:
            projects = [project for project in projects if project.priority == arguments.priority]
        if arguments.owner:
            wanted = arguments.owner.casefold()
            projects = [project for project in projects if (project.owner or "").casefold() == wanted]
        if arguments.json_output:
            print(json_text({"projects": [project.public(store.root) for project in projects]}))
        else:
            print(grouped_projects(projects))
    elif command == "show":
        project = store.resolve(arguments.project)
        content = store._read_text(project.path)
        if arguments.json_output:
            print(json_text({"project": {**project.public(store.root), "content": content}}))
        else:
            print(content, end="" if content.endswith("\n") else "\n")
    elif command == "search":
        matches = store.search(arguments.query, arguments.status, arguments.priority)
        if arguments.json_output:
            print(json_text({"matches": matches}))
        else:
            for match in matches:
                print(f"{match['project']}\t{match['path']}:{match['line']}\t{match['text']}")
    elif command == "create":
        project = store.create(
            arguments.project, arguments.status, arguments.priority, arguments.parent
        )
        emit_path(store, project.path, arguments.json_output, "created")
        if not arguments.no_edit and sys.stdin.isatty() and sys.stdout.isatty():
            open_editor(project.path)
    elif command == "edit":
        open_editor(store.resolve(arguments.project).path)
    elif command == "owner":
        project, changed = store.set_owner(arguments.project, None if arguments.clear else arguments.owner)
        emit_path(store, project.path, arguments.json_output, "updated" if changed else "unchanged")
    elif command == "priority":
        project, changed = store.set_priority(arguments.project, arguments.priority)
        emit_path(store, project.path, arguments.json_output, "updated" if changed else "unchanged")
    elif command in ("status", "done"):
        new_status = arguments.status if command == "status" else "completed"
        project, changed = store.set_status(arguments.project, new_status)
        emit_path(store, project.path, arguments.json_output, "updated" if changed else "unchanged")
        if command == "done":
            print("Record whether the project shipped, was abandoned, or was superseded.", file=sys.stderr)
    elif command == "check":
        issues = store.check(instructions_enabled(root)) + site_workflow_issues(root) + ios_app_issues(root)
        # Warnings print but never fail the gate; `valid` and the exit code
        # follow errors alone.
        errors = [issue for issue in issues if issue.severity == "error"]
        if arguments.json_output:
            print(json_text({"valid": not errors, "issues": [issue.__dict__ for issue in issues]}))
        else:
            for issue in issues:
                prefix = "warning: " if issue.severity == "warning" else ""
                print(f"{prefix}{issue.path}: {issue.message} [{issue.code}]", file=sys.stderr)
            if not errors:
                print("Project plans are valid.")
        return 0 if not errors else 65
    return 0


def parse(argv: list[str] | None) -> argparse.Namespace:
    try:
        return parser().parse_args(argv)
    except SystemExit as stop:
        # A usage error from an old command is often a newer skill calling a
        # subcommand or flag it lacks, so the warning follows argparse's.
        if stop.code:
            warn_of_stale_release()
        flush_stdout()
        raise


def flush_stdout() -> None:
    """Flush now what Python would flush at exit, where a closed reader makes it print "Exception ignored".

    `sys.stdout` is None when the command starts with its stdout closed.
    """

    if sys.stdout is not None:
        sys.stdout.flush()


def run_command(argv: list[str] | None) -> int:
    """Run the command `argv` names and return its exit status, reporting a failure on stderr."""

    try:
        arguments = parse(argv)
        if arguments.command not in ("upgrade", "version", "help"):
            warn_of_stale_release()
        return run(arguments)
    except BrokenPipeError:
        raise
    except ProjectorError as error:
        print(f"project: {error}", file=sys.stderr)
        return error.exit_code
    except (OSError, UnicodeDecodeError) as error:
        print(f"project: {error}", file=sys.stderr)
        return 65


def main(argv: list[str] | None = None) -> int:
    try:
        status = run_command(argv)
        flush_stdout()
        return status
    except BrokenPipeError:
        # The reader of stdout has gone away, as `head` does once it has its
        # lines. Pointing stdout at the null device keeps the flush at exit
        # from failing on what is still buffered. 141 is 128 + SIGPIPE, the
        # status a shell reports when a closed pipe ends `cat` or `git`.
        if sys.stdout is not None:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 141


if __name__ == "__main__":
    raise SystemExit(main())
