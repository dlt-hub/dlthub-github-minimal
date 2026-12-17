# /// script
# requires-python = ">=3.10"
# dependencies = ["dlthub-client>=0.27.7,<1", "httpx"]
# ///
"""One-time setup: connect a repository created from this template to dltHub CI/CD.

    uv run --env-file .env https://raw.githubusercontent.com/dlt-hub/dlthub-github-minimal/main/.github/dlthub/dlthub_setup.py [repo-name] [--public]

Creates a GitHub repository from the template (private by default), then sets everything up in it:
- empty directory (a lone .env is ignored): the template is copied to "." and the repo is named
  after the directory;
- non-empty directory: the template is copied to ./<repo-name> (asked for if not given).

Env: DLTHUB_API_KEY (required): a user-level key, belonging to a single organization.
"""
import argparse
import itertools
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import dlthub_sdk
import httpx

TEMPLATE = "dlt-hub/dlthub-github-minimal"
# Setup files (script, tests, instructions) that belong to the template, not to the generated project.
SETUP_DIR = Path(".github/dlthub")
# Files the template must ship itself: `dlthub-init` does not generate them, and `dlthub deploy` needs them.
REQUIRED_FILES = ("__deployment__.py",)

log = logging.getLogger("setup")


class SetupError(Exception):
    """A setup step failed; the message is shown to the user."""


def configure_logging() -> None:
    """Log plain messages to stdout, without touching the root logger (httpx is chatty at INFO)."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def run(*cmd: str, input: str | None = None) -> str:
    """Run a command and return its stripped stdout; raise `SetupError` if it exits non-zero."""
    r = subprocess.run(cmd, input=input, text=True, capture_output=True, check=False)
    if r.returncode:
        raise SetupError(f"{' '.join(cmd[:3])}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


def check_prerequisites() -> str:
    """Check the required tools and GitHub login; return the dltHub API key from the environment."""
    key = os.environ.get("DLTHUB_API_KEY")
    if not key:
        raise SetupError("set DLTHUB_API_KEY")
    for tool in ("git", "gh", "uvx"):
        run(tool, "--version")
    run("gh", "auth", "status")
    return key


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line (`argv` defaults to `sys.argv[1:]`)."""
    parser = argparse.ArgumentParser(description="Connect a new repository created from this template to dltHub CI/CD.")
    parser.add_argument("repo_name", nargs="?", help="repository name; asked for when the directory is not empty")
    parser.add_argument("--public", action="store_true", help="create a public repository (default: private)")
    return parser.parse_args(argv)


def resolve_target(repo_name: str | None, here: Path) -> tuple[str, Path]:
    """Return the repository name and the local directory the template is copied to.

    An empty directory (a lone .env is ignored) is used as is and names the repository;
    otherwise the template goes to ./<repo-name>, which is asked for when not given.
    """
    if not any(p.name != ".env" for p in here.iterdir()):
        return here.name, here
    name = repo_name or input("Repository name: ").strip()
    if not name:
        raise SetupError("a repository name is required")
    target = here / name.split("/")[-1]
    if target.exists():
        raise SetupError(f"{target} already exists")
    return name, target


def wait_for_template(retries: int = 10, delay: float = 2.0) -> None:
    """Wait until the template copy (asynchronous on GitHub) has a branch on `origin`."""
    for _ in range(retries):
        try:
            if run("git", "ls-remote", "--heads", "origin"):
                return
        except SetupError:
            pass
        time.sleep(delay)
    raise SetupError("the new repository has no branch yet; try again in a moment")


def create_repository(name: str, target: Path, public: bool) -> tuple[str, str]:
    """Create the GitHub repository from the template, check out its default branch in `target`.

    Return the `owner/repo` slug and the default branch name. Also exports GH_REPO so later
    `gh` calls target the new repository.
    """
    log.info("\n==> creating %s from template %s", name, TEMPLATE)
    url = run("gh", "repo", "create", name, "--template", TEMPLATE, "--public" if public else "--private").split()[-1]
    slug = url.removeprefix("https://github.com/")
    os.environ["GH_REPO"] = slug

    target.mkdir(exist_ok=True)
    os.chdir(target)
    run("git", "init", "--quiet")
    run("git", "remote", "add", "origin", f"{url}.git")
    wait_for_template()
    run("git", "fetch", "--quiet", "origin")
    branch = run("git", "ls-remote", "--symref", "origin", "HEAD").split()[1].removeprefix("refs/heads/")
    run("git", "checkout", "--quiet", "-B", branch, f"origin/{branch}")
    log.info("Repository: %s", slug)
    return slug, branch


def scaffold_cmd() -> list[str]:
    """Build the `dlthub-init` command line.

    --skip keeps the template's files and only creates missing ones, --yes never prompts,
    --no-sync leaves `uv sync` to CI. init fails when it detects several coding agents, so
    DLTHUB_AGENT can pick one.
    """
    cmd = ["uvx", "dlthub-init@latest", "--skip", "--yes", "--no-sync", "--no-telemetry"]
    agent = os.environ.get("DLTHUB_AGENT")
    return [*cmd, *(["--agent", agent] if agent else []), "."]


def scaffold(root: Path = Path(".")) -> None:
    """Run `dlthub-init` in `root` and check that the files `dlthub deploy` needs exist."""
    log.info("\n==> scaffolding the project (uvx dlthub-init)")
    subprocess.run(scaffold_cmd(), check=True, cwd=root)
    missing = [f for f in (*REQUIRED_FILES, "pyproject.toml") if not (root / f).is_file()]
    if missing:
        raise SetupError(f"missing after scaffolding: {', '.join(missing)}")


def unique_name(base: str, taken: set[str]) -> str:
    """Return `base`, or `base-2`, `base-3`, ... the first one not in `taken`."""
    candidates = itertools.chain([base], (f"{base}-{i}" for i in itertools.count(2)))
    return next(n for n in candidates if n not in taken)


def create_workspace(key: str, repo_name: str):
    """Create a dltHub workspace named after the repo (made unique); return `(workspace, org_id, name)`."""
    log.info("\n==> dltHub workspace")
    with dlthub_sdk.connect(token=key) as rt:
        orgs = list(rt.organizations.list())
        if len(orgs) != 1:
            raise SetupError(f"the key belongs to {len(orgs)} organizations; expected exactly 1")
        org_id = orgs[0].id
        taken = {w.name for w in rt.workspaces.list(organization_id=org_id)}
        name = unique_name(repo_name, taken)  # rename it later in the dashboard
        ws = rt.workspaces.create(name=name, description="Deployed by GitHub Actions", organization_id=org_id)
    log.info("created workspace %s", name)
    return ws, org_id, name


def create_ci_key(key: str, workspace_id: str, name: str) -> str:
    """Create a workspace-scoped developer key for CI and return it.

    There is no SDK method yet, hence the plain REST call. The `owner` role is refused and
    365 days is the maximum lifetime.
    """
    resp = httpx.post(
        f"{dlthub_sdk._DEFAULT_BASE_URL.rstrip('/')}/api/v1/workspaces/{workspace_id}/api-keys",
        headers={"Authorization": f"Bearer {key}"},
        json={"name": f"github-actions-{name}", "role": "developer", "expires_in_days": 365},
        timeout=30,
    )
    if resp.is_error:
        raise SetupError(f"could not create a workspace API key: HTTP {resp.status_code} {resp.text[:200]}")
    log.info("created a workspace API key for CI (developer, 365 days)")
    return resp.json()["key"]


def configure_github(ci_key: str, workspace_id: str, org_id: str) -> None:
    """Store the CI key as a repository secret and the workspace/organization ids as variables."""
    log.info("\n==> GitHub configuration")
    run("gh", "secret", "set", "DLTHUB_API_KEY", input=ci_key)
    run("gh", "variable", "set", "DLTHUB_WORKSPACE_ID", "--body", workspace_id)
    run("gh", "variable", "set", "DLTHUB_ORGANIZATION_ID", "--body", org_id)


def push(branch: str) -> None:
    """Remove the template-only setup files, commit everything and push to the default branch.

    The push starts the production deploy.
    """
    log.info("\n==> pushing the project (starts the production deploy)")
    shutil.rmtree(SETUP_DIR, ignore_errors=True)  # the script is already loaded, so this is safe
    run("git", "add", "--all")
    run("git", "commit", "--quiet", "-m", "Add dltHub project and CI/CD")
    run("git", "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")


def main() -> None:
    """Set up a new repository, dltHub workspace and CI/CD end to end."""
    configure_logging()
    args = parse_args()
    try:
        key = check_prerequisites()
        name, target = resolve_target(args.repo_name, Path.cwd())
        slug, branch = create_repository(name, target, public=args.public)
        scaffold()
        ws, org_id, ws_name = create_workspace(key, slug.split("/")[1])
        ci_key = create_ci_key(key, ws.id, ws_name)
        configure_github(ci_key, ws.id, org_id)
        push(branch)
    except SetupError as e:
        log.error("setup failed: %s", e)
        sys.exit(1)
    log.info("\nDone. Workspace '%s' (rename it in the dashboard if you like).", ws_name)
    log.info("Deploy: https://github.com/%s/actions", slug)


if __name__ == "__main__":
    main()
