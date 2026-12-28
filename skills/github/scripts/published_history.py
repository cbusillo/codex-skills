# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from urllib.parse import unquote, urlsplit

GitReader = Callable[..., str]
INVENTORY_REFS = ("HEAD", "refs/heads/*", "refs/tags/*")
REDIRECT_ENV = {
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_NAMESPACE",
}


class PublicationError(ValueError):
    pass


def git_environment() -> dict[str, str]:
    return {
        **{key: value for key, value in os.environ.items() if key not in REDIRECT_ENV},
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }


def git(repo: Path | str, *args: str, input_text: str | None = None) -> str:
    result = subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        errors="surrogateescape",
        input=input_text,
        stdin=subprocess.DEVNULL if input_text is None else None,
        timeout=30,
        env=git_environment(),
    )
    if result.returncode:
        raise PublicationError("publication evidence unavailable")
    return result.stdout.strip()


def verify_original_history(repo: Path | str, run: GitReader = git) -> None:
    grafts = Path(run(repo, "rev-parse", "--path-format=absolute", "--git-path", "info/grafts"))
    if grafts.exists() and grafts.stat().st_size:
        raise PublicationError("legacy grafts alter history; retry with GIT_GRAFT_FILE=/dev/null to verify original history")


def verify_remote(repo: Path | str, remote: str, run: GitReader = git) -> None:
    url = run(repo, "remote", "get-url", remote)
    local = url
    if url.startswith("file://"):
        local = unquote(urlsplit(url).path)
    elif re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", url) or (":" in url and "/" not in url.split(":", 1)[0]):
        return
    path = Path(os.path.expanduser(local))
    if not path.is_absolute():
        path = Path(repo) / path
    try:
        common = Path(run(path, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        try:
            root = Path(run(path, "rev-parse", "--show-toplevel"))
        except PublicationError:
            root = Path(run(path, "rev-parse", "--absolute-git-dir"))
    except PublicationError as exc:
        raise PublicationError(f"cannot resolve the {remote} local repository; use an absolute repository path") from exc
    if not (path.samefile(root) or path.samefile(common)):
        raise PublicationError(f"the {remote} local path is not a repository root")
    own = Path(run(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if common.samefile(own):
        raise PublicationError(f"the {remote} remote points to this repository; publish to an independent remote first")
    alternates = common / "objects/info/alternates"
    if alternates.exists() and alternates.stat().st_size:
        raise PublicationError(f"the {remote} local repository borrows objects; publish to an independent object store first")
    config = run(path, "config", "--local", "--name-only", "--list")
    if (common / "shallow").exists() or re.search(r"(?m)^(extensions\.partialclone|remote\..*\.promisor)$", config):
        raise PublicationError(f"the {remote} local repository has incomplete history or objects")


def advertisement(
    repo: Path | str, remote: str, run: GitReader = git, patterns: tuple[str, ...] = INVENTORY_REFS
) -> tuple[dict[str, str], str | None]:
    verify_remote(repo, remote, run)
    try:
        output = run(repo, "ls-remote", "--symref", "--", remote, *patterns)
    except PublicationError as exc:
        raise PublicationError(f"cannot read the {remote} remote") from exc
    refs: dict[str, str] = {}
    default = None
    for line in output.splitlines():
        value, _, ref = line.partition("\t")
        if value.startswith("ref: refs/heads/") and ref == "HEAD":
            default = value.removeprefix("ref: refs/heads/")
        elif re.fullmatch(r"[0-9a-f]{40,64}", value):
            refs[ref] = value
    return refs, default


def available_tips(repo: Path | str, tips: Iterable[str], run: GitReader = git) -> list[str]:
    tips = set(tips)
    if not tips:
        return []
    objects = run(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)", input_text="\n".join(tips) + "\n")
    return [line.split()[0] for line in objects.splitlines() if line.split()[-1] in {"commit", "tag"}]


def unpublished(repo: Path | str, roots: Iterable[str], tips: Iterable[str], run: GitReader = git) -> dict[str, str]:
    tips = set(tips)
    remaining = set(roots) - tips
    if not remaining:
        return {}
    available = available_tips(repo, tips, run)
    output = run(
        repo,
        "rev-list",
        "--no-commit-header",
        "--format=%H %T",
        "--stdin",
        input_text="\n".join([*remaining, *(f"^{tip}" for tip in available)]) + "\n",
    )
    return dict(line.split() for line in output.splitlines())


def ref_coverage(repo: Path | str, oid: str, tips: dict[str, str], *, ancestors: bool, run: GitReader = git) -> dict:
    for ref, tip in tips.items():
        if tip == oid:
            return {"state": "covered", "method": "exact_advertisement", "remote_ref": ref}
    if ancestors:
        for ref, tip in tips.items():
            if ":refs/heads/" not in ref:
                continue
            try:
                run(repo, "merge-base", "--is-ancestor", oid, tip)
            except PublicationError:
                continue
            return {"state": "covered", "method": "ancestor_of_live_tip", "remote_ref": ref}
    return {"state": "unknown", "method": "unknown", "remote_ref": None}


def commits_replaced_by_amend(repo: Path | str, ref: str, run: GitReader = git) -> set[str]:
    log = Path(run(repo, "rev-parse", "--path-format=absolute", "--git-path", f"logs/{ref}"))
    if not log.is_file():
        return set()
    entries = log.read_bytes().decode(errors="surrogateescape")
    replaced: dict[str, bool] = {}
    for old, new, action in re.findall(r"(?m)^([0-9a-f]{40,64}) ([0-9a-f]{40,64}) [^\t\n]*\t?(.*)$", entries):
        replaced[old] = action.startswith("commit (amend):")
        replaced[new] = False
    return {commit for commit, amended in replaced.items() if amended}


def check_retirement(repo: Path | str, run: GitReader = git) -> None:
    verify_original_history(repo, run)
    head = run(repo, "rev-parse", "HEAD")
    branch = run(repo, "rev-parse", "--symbolic-full-name", "HEAD").removeprefix("refs/heads/")
    reflogs = ["HEAD", *([f"refs/heads/{branch}"] if branch != "HEAD" else [])]
    history = set[str]()
    for ref in reflogs:
        logged = run(repo, "rev-list", "--walk-reflogs", "--no-commit-header", "--format=%H", ref).split()
        history |= set(logged) - commits_replaced_by_amend(repo, ref, run)
    snapshots = run(
        repo,
        "rev-list",
        "--no-commit-header",
        "--format=%T %H",
        "--stdin",
        "--not",
        head,
        "--branches",
        "--tags",
        input_text="\n".join(history) + "\n",
    )
    preserved = (
        set(run(repo, "rev-list", "--no-commit-header", "--format=%T", head, "--branches", "--tags").split()) if snapshots else set()
    )
    roots = {head, *(line.split()[1] for line in snapshots.splitlines() if line.split()[0] not in preserved)}
    names = run(repo, "remote").splitlines()
    branch_remote = run(repo, "config", "--default", "", "--get", f"branch.{branch}.remote")
    remotes = dict.fromkeys(
        [
            *(["origin"] if "origin" in names else []),
            *(["upstream"] if "upstream" in names else []),
            *([branch_remote] if branch_remote in names and branch_remote != "." else []),
        ]
    )
    for remote in remotes:
        refs, _ = advertisement(repo, remote, run, (*INVENTORY_REFS, "refs/pull/*/head"))
        remaining = unpublished(repo, roots, refs.values(), run)
        if not remaining:
            return
        available = available_tips(repo, refs.values(), run) if snapshots else []
        if available:
            preserved.update(run(repo, "rev-list", "--no-commit-header", "--format=%T", *available).split())
        roots = {commit for commit, tree in remaining.items() if commit == head or tree not in preserved}
        if not roots:
            return
    raise PublicationError(
        "HEAD or unique retirement reflog content is not on origin, upstream or its branch remote; preserve it on a branch or publish it first"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify retirement history against live independent remotes without changing refs")
    parser.add_argument("repo", type=Path)
    args = parser.parse_args()
    try:
        check_retirement(args.repo)
    except (PublicationError, OSError, subprocess.TimeoutExpired) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
