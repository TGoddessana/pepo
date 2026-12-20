"""Remote sync beyond fetch / push, paused operations, and keeping the local base current.

orca rows this covers (tmp/orca/src/shared/source-control/dropdown/
source-control-dropdown-item-types.ts:22-38): pull, fast_forward, sync, force_push, rebase_base,
abort_merge, abort_rebase, continue_rebase. A terminal can also finish what it shows, so merge,
cherry-pick, revert and git am get continue and abort too.
"""

from __future__ import annotations

import re
from pathlib import Path

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.git.runner import GitError, GitResult, git

from .masking import mask

# tmp/orca/src/shared/git/remotes/git-remote-error.ts:15-21
DIVERGENT = re.compile(
    r"Need to specify how to reconcile divergent branches|"
    r"divergent branches and need to specify how to reconcile them",
    re.I,
)
MERGE_RECONCILE = ["--no-rebase"]
PULL_MODES = {"merge": ["--no-rebase"], "rebase": ["--rebase"], "ff-only": ["--ff-only"]}
OPERATIONS = ("merge", "rebase", "cherry-pick", "revert", "am")
LONG = 300.0


def _refuse(message: str) -> RpcError:
    return RpcError(ErrorCode.BAD_STATE, message)


async def _out(wt, *args: str) -> str:
    return (await git(*args, cwd=wt.path)).stdout.strip()


async def git_dir(wt) -> Path:
    return Path(await _out(wt, "rev-parse", "--absolute-git-dir"))


def operation_in(gitdir: Path) -> str:
    """tmp/orca/src/main/git/source-control/mutations/git-conflict-operation.ts:27-62: the order
    matters (a rebase that stops on a pick also leaves CHERRY_PICK_HEAD), and `git am` shares
    rebase-apply with the apply backend, told apart by its `applying` marker."""
    if (gitdir / "MERGE_HEAD").exists():
        return "merge"
    if (gitdir / "rebase-merge").exists():
        return "rebase"
    if (gitdir / "rebase-apply").exists():
        return "am" if (gitdir / "rebase-apply" / "applying").exists() else "rebase"
    if (gitdir / "CHERRY_PICK_HEAD").exists():
        return "cherry-pick"
    if (gitdir / "REVERT_HEAD").exists():
        return "revert"
    return ""


async def operation(wt) -> str:
    return operation_in(await git_dir(wt))


def _label(op: str) -> str:
    return "git am" if op == "am" else op


async def operation_view(wt, conflicts: int) -> dict:
    """What the Source Control heading and the operation menu need."""
    gitdir = await git_dir(wt)
    op = operation_in(gitdir)
    view = dict(operation=op, operation_ready=bool(op) and not conflicts)
    if op == "rebase":
        folder = gitdir / ("rebase-merge" if (gitdir / "rebase-merge").exists() else "rebase-apply")
        for key, names in (("step", ("msgnum", "next")), ("steps", ("end", "last"))):
            for name in names:
                try:
                    view["operation_" + key] = int((folder / name).read_text().strip())
                    break
                except (OSError, ValueError):
                    continue
        try:
            head = (folder / "head-name").read_text().strip()
            view["operation_branch"] = head.removeprefix("refs/heads/")
        except OSError:
            pass
    return view


def _summary(result: GitResult) -> str:
    return mask((result.stdout + result.stderr).strip())


async def _guarded(wt, *args: str) -> dict:
    """Run a command that may stop on conflicts. A stop is a state to resolve, not an error."""
    result = await git(*args, cwd=wt.path, check=False, timeout=LONG)
    if result.ok:
        return dict(message=_summary(result))
    op = await operation(wt)
    if op:
        return dict(message=_summary(result), conflict=True, operation=op)
    raise GitError(result)


async def _no_operation(wt, verb: str) -> None:
    # tmp/orca/src/main/git/remotes/remote.ts:84-88
    op = await operation(wt)
    if op:
        raise _refuse(f"Finish or abort the {_label(op)} in progress before {verb}.")


async def pull(wt, mode: str = "") -> dict:
    """`git pull` with the user's configured strategy. When git refuses because the branches
    diverged and nothing is configured, retry as a merge, as orca does
    (tmp/orca/src/main/git/remotes/remote.ts:121-143, runPullWithDivergenceFallback)."""
    await _no_operation(wt, "pulling")
    if mode and mode not in PULL_MODES:
        raise RpcError(ErrorCode.INVALID_PARAMS, "Unknown pull mode")
    args = PULL_MODES.get(mode, [])
    result = await git("pull", *args, cwd=wt.path, check=False, timeout=LONG)
    if not result.ok and not args and DIVERGENT.search(result.stderr + result.stdout):
        result = await git("pull", *MERGE_RECONCILE, cwd=wt.path, check=False, timeout=LONG)
    if result.ok:
        return dict(message=_summary(result))
    op = await operation(wt)
    if op:
        return dict(message=_summary(result), conflict=True, operation=op)
    raise GitError(result)


async def push(wt, *, force: bool = False) -> dict:
    # tmp/orca/src/main/git/remotes/remote.ts:40-43: a half applied patch series is not a branch
    if await operation(wt) == "am":
        raise _refuse("Finish or abort the git am in progress before pushing.")
    args = ["push"]
    if force:
        # never plain --force: the lease refuses to overwrite commits nobody here has seen
        args.append("--force-with-lease")
    result = await git(*args, cwd=wt.path, timeout=LONG)
    return dict(message=_summary(result))


async def sync(wt) -> dict:
    """orca's Sync: pull, then push what is left."""
    pulled = await pull(wt)
    if pulled.get("conflict"):
        return pulled
    pushed = await push(wt)
    return dict(message="\n".join(filter(None, (pulled["message"], pushed["message"]))))


async def split_base(wt, base: str) -> tuple[str, str]:
    """("origin", "main") for "origin/main"; ("", "main") for a branch with no remote."""
    remotes = (await _out(wt, "remote")).splitlines()
    for remote in sorted(remotes, key=len, reverse=True):
        if base.startswith(remote + "/"):
            return remote, base[len(remote) + 1 :]
    branch = base.removeprefix("refs/heads/")
    remote = await git("config", "--get", f"branch.{branch}.remote", cwd=wt.path, check=False)
    return (remote.stdout.strip() if remote.ok else ""), branch


async def rebase_onto_base(wt, base: str) -> dict:
    """Rebase the branch on its base ref, fetching the base first when it lives on a remote
    (tmp/orca/src/main/git/remotes/remote-rebase.ts:32-120)."""
    await _no_operation(wt, "rebasing")
    if not base or base.startswith("-"):
        raise _refuse("This workspace has no base branch to rebase on.")
    dirty = await _out(wt, "status", "--porcelain", "--untracked-files=no")
    autostash = await git(
        "config", "--bool", "--get", "--default=false", "rebase.autoStash", cwd=wt.path, check=False
    )
    if dirty and autostash.stdout.strip() != "true":
        # git would refuse; say why before it does (orca rebaseBlockedByDirtyTree)
        raise _refuse("Commit or stash your changes before rebasing.")
    remote, branch = await split_base(wt, base)
    ref = base
    if remote:
        await git("fetch", "--no-write-fetch-head", remote, branch, cwd=wt.path, timeout=LONG)
        ref = f"refs/remotes/{remote}/{branch}"
    await _out(wt, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    return await _guarded(wt, "rebase", ref)


async def continue_operation(wt, conflicts: int) -> dict:
    op = await operation(wt)
    if not op:
        raise _refuse("Nothing is in progress.")
    if conflicts:
        raise _refuse("Resolve the conflicts first, then continue.")
    # GIT_EDITOR=true (git_env): the prepared message is kept, no editor opens in the daemon
    return await _guarded(wt, op, "--continue")


async def abort_operation(wt, expected: str) -> dict:
    """`expected` is the operation the person saw: a different one that started meanwhile is
    not aborted (orca assertOperationRunIdentity, operation-run-identity.ts)."""
    op = await operation(wt)
    if not op or op != expected:
        raise _refuse("The operation changed. Refresh and try again.")
    result = await git(op, "--abort", cwd=wt.path, timeout=LONG)
    return dict(message=_summary(result) or f"{_label(op)} aborted")


# ---------------------------------------------------------------- local base branch


async def _reserved(repo: str, full_ref: str) -> tuple[bool, str]:
    """(a rebase or bisect holds the branch, the worktree that has it checked out)."""
    listing = (await git("worktree", "list", "--porcelain", cwd=repo)).stdout
    owner = ""
    path = ""
    for line in listing.splitlines():
        if line.startswith("worktree "):
            path = line[9:]
        elif line == f"branch {full_ref}":
            owner = path
    common = Path(
        (
            await git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=repo)
        ).stdout.strip()
    )
    gitdirs = [common, *(p for p in (common / "worktrees").glob("*") if p.is_dir())]
    for gitdir in gitdirs:
        for name in ("rebase-merge/head-name", "rebase-apply/head-name", "BISECT_START"):
            try:
                value = (gitdir / name).read_text().strip()
            except OSError:
                continue
            if value in (full_ref, full_ref.removeprefix("refs/heads/")):
                return True, owner
    return False, owner


async def refresh_local_base(repo: str, base: str, *, fetch: bool = True) -> dict:
    """Fast-forward the local base branch to its remote. Never anything but a fast-forward, and
    a branch that is checked out moves only through its own checkout.

    orca: tmp/orca/src/shared/worktree/base-refs/local-base-branch-fast-forward.ts:62-83,88-130
    (refreshLocalBaseRefOnWorktreeCreate, "Keep local main up to date")."""
    here = type("Repo", (), {"path": repo})()
    remote, branch = await split_base(here, base)
    if not remote or not branch or branch.startswith("-"):
        return dict(status="nothing_to_do")
    full, tracking = f"refs/heads/{branch}", f"refs/remotes/{remote}/{branch}"
    try:
        if fetch:
            await git("fetch", "--no-write-fetch-head", remote, branch, cwd=repo, timeout=LONG)

        async def oid(ref: str) -> str:
            found = await git(
                "rev-parse", "--verify", "--quiet", ref + "^{commit}", cwd=repo, check=False
            )
            return found.stdout.strip() if found.ok else ""

        local, target = await oid(full), await oid(tracking)
        if not local or not target or local == target:
            return dict(status="nothing_to_do")
        reserved, owner = await _reserved(repo, full)
        if reserved:
            return dict(status="nothing_to_do")
        ancestor = await git("merge-base", "--is-ancestor", local, target, cwd=repo, check=False)
        if ancestor.code == 1:
            return dict(status="skipped_not_fast_forward", branch=branch)
        if ancestor.code != 0:
            raise GitError(ancestor)
        behind = int(
            (await git("rev-list", "--count", f"{local}..{target}", cwd=repo)).stdout.strip() or 0
        )
        if owner:
            # only that checkout may move it; flags switch off hooks, gc, autostash and merge
            # options so this stays a plain fast-forward (orca ownerFastForwardArgs)
            await git(
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "gc.auto=0",
                "-c",
                "maintenance.auto=false",
                "-c",
                "merge.autoStash=false",
                "-c",
                f"branch.{branch}.mergeOptions=",
                "merge",
                "--ff-only",
                "--no-verify-signatures",
                "--no-overwrite-ignore",
                "--no-stat",
                "-q",
                target,
                cwd=owner,
                timeout=LONG,
            )
        else:
            await git("update-ref", full, target, local, cwd=repo)
        return dict(status="updated", branch=branch, behind=behind, owner=owner)
    except GitError as e:
        return dict(status="skipped_error", branch=branch, error=mask(e.stderr.strip())[:300])
