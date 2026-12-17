#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["dlthub-client>=0.27.7,<1"]
# ///
"""Create and archive the ephemeral dltHub workspace of a pull request (`--staging per-pr`).

    uv run .github/scripts/pr_workspace.py ensure  --name <repo>-pr-<number> [--description ...]
    uv run .github/scripts/pr_workspace.py archive --name <repo>-pr-<number>

The workspace is named after the pull request, so every push to the PR reuses it and concurrent
PRs never collide. Its id is not static: `ensure` prints it and writes it to `$GITHUB_OUTPUT`,
and the deploy step passes it to `dlthub deploy` as `RUNTIME__WORKSPACE_ID`.

It declares its own dependencies (PEP 723), so `uv run` needs no project environment.

Env:
- DLTHUB_USER_API_KEY: a user-level key (`dlt_u_...`); workspace keys cannot create workspaces.
- DLTHUB_ORGANIZATION_ID: the organization that holds the workspaces.
"""
import argparse
import os
import sys

import dlthub_sdk


def find_workspace(runtime, organization_id: str, name: str):
    """Return the live workspace called `name`, or None. Archived workspaces are not listed."""
    matches = [w for w in runtime.workspaces.list(organization_id=organization_id) if w.name == name]
    return matches[0] if matches else None


def ensure_workspace(runtime, organization_id: str, name: str, description: str | None = None):
    """Return the workspace called `name`, creating it when it does not exist yet."""
    return find_workspace(runtime, organization_id, name) or runtime.workspaces.create(
        name=name, description=description, organization_id=organization_id
    )


def archive_workspace(runtime, organization_id: str, name: str) -> bool:
    """Archive the workspace called `name`; return whether one was archived.

    A missing workspace is fine (the PR may never have been deployed). A workspace that refuses
    to archive, for example while a job run is active, is reported but not fatal.
    """
    workspace = find_workspace(runtime, organization_id, name)
    if workspace is None:
        return False
    try:
        workspace.archive()
    except dlthub_sdk.Conflict as e:
        print(f"::warning::could not archive workspace {name}: {e}")
        return False
    return True


def emit_output(key: str, value: str) -> None:
    """Print `key=value` and append it to `$GITHUB_OUTPUT` when running in GitHub Actions."""
    print(f"{key}={value}")
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def main() -> None:
    """Run the `ensure` or `archive` subcommand."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    ensure = sub.add_parser("ensure", help="create the workspace if needed and print its id")
    ensure.add_argument("--description")
    sub.add_parser("archive", help="archive the workspace")
    for p in sub.choices.values():
        p.add_argument("--name", required=True, help="workspace name, derived from the PR number")
    args = parser.parse_args()

    key, org_id = os.environ.get("DLTHUB_USER_API_KEY"), os.environ.get("DLTHUB_ORGANIZATION_ID")
    if not (key and org_id):
        sys.exit("set DLTHUB_USER_API_KEY and DLTHUB_ORGANIZATION_ID")
    with dlthub_sdk.connect(token=key, organization_id=org_id) as runtime:
        if args.command == "ensure":
            emit_output("workspace_id", ensure_workspace(runtime, org_id, args.name, args.description).id)
        else:
            archived = archive_workspace(runtime, org_id, args.name)
            print(f"{'archived' if archived else 'nothing to archive:'} {args.name}")


if __name__ == "__main__":
    main()
