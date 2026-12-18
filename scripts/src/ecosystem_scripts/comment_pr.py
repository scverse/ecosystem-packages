"""Post a new package's validation errors as a PR comment.

Runs in a `workflow_run`-triggered workflow, since fork PRs only get a read-only token.
The artifact it reads was created by PR code, so everything in it is untrusted data:
the PR number is checked against the triggering run, and the package ID comes from the GitHub API.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TypeGuard, cast

from github import Auth, Github

from ._logging import log, setup_logging

COMMENT_MARKER = "<!-- validate-registry -->"
BOT_LOGIN = "github-actions[bot]"
NEW_PACKAGE_RE = re.compile(r"packages/([\w.-]+)/meta\.yaml")


def code_block(text: str) -> str:
    """Fence `text` so that it can't close the fence early."""
    fence = "`" * max([3, *(len(m) + 1 for m in re.findall("`+", text))])
    return f"{fence}\n{text}\n{fence}"


def comment_body(pkg_id: str, pkg_errors: Sequence[str] | None) -> str:
    if pkg_errors is None:
        body = (
            f"### ⏳ Couldn’t finish validating `{pkg_id}`\n\n"
            "A server rate-limited us or had an error. This comment will be updated on the next run."
        )
    elif pkg_errors:
        body = f"### ❌ Validation errors for `{pkg_id}`\n\n" + "\n\n".join(map(code_block, pkg_errors))
    else:
        body = f"### ✅ `{pkg_id}` passes validation"
    return f"{COMMENT_MARKER}\n{body}"


def main(args: Sequence[str] | None = None) -> None:
    setup_logging()
    if args is None:
        args = sys.argv[1:]
    if len(args) != 1:
        sys.exit("Usage: comment-pr <artifact-dir>  (with $HEAD_SHA and $HEAD_REPO of the triggering run)")
    artifact_dir = Path(args[0])

    pr_number = int((artifact_dir / "pr_number").read_text())
    repo = Github(auth=Auth.Token(os.environ["GITHUB_TOKEN"])).get_repo(os.environ["GITHUB_REPOSITORY"])
    pr = repo.get_pull(pr_number)
    if (pr.head.sha, pr.head.repo.full_name) != (os.environ["HEAD_SHA"], os.environ["HEAD_REPO"]):
        sys.exit(f"PR #{pr_number} doesn’t belong to the triggering workflow run.")

    new_pkgs = [m[1] for f in pr.get_files() if f.status == "added" and (m := NEW_PACKAGE_RE.fullmatch(f.filename))]
    if len(new_pkgs) != 1:
        log.info(f"PR #{pr_number} adds {len(new_pkgs)} packages, not commenting.")
        return
    [pkg_id] = new_pkgs

    all_errors = cast("dict[str, object]", json.loads((artifact_dir / "errors.json").read_text()))
    pkg_errors = all_errors.get(pkg_id, ...)  # missing → malformed
    if pkg_errors is not None and not is_str_seq(pkg_errors):
        sys.exit(f"Malformed errors for {pkg_id}.")

    body = comment_body(pkg_id, pkg_errors)
    # A comment is only created when there are errors, but an existing one is updated
    # once they are fixed or the result is inconclusive (`None`).
    ours = (c for c in pr.get_issue_comments() if c.user.login == BOT_LOGIN and c.body.startswith(COMMENT_MARKER))
    if comment := next(ours, None):
        comment.edit(body)
    elif pkg_errors:
        pr.create_issue_comment(body)


def is_str_seq(strs: object) -> TypeGuard[Sequence[str]]:
    return isinstance(strs, Sequence) and not isinstance(strs, str) and all(isinstance(e, str) for e in strs)


if __name__ == "__main__":
    main()
