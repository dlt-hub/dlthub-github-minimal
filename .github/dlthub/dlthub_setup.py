# /// script
# requires-python = ">=3.10"
# dependencies = ["dlthub-client>=0.27.7,<1", "httpx"]
# ///
"""One-time setup: connect a repository created from this template to dltHub CI/CD.

    uv run --env-file .env https://raw.githubusercontent.com/dlt-hub/dlthub-github-minimal/main/.github/dlthub/dlthub_setup.py [repo-name] [--public] [--staging]

Creates a GitHub repository from the template (private by default), then sets everything up in it:
- empty directory (a lone .env is ignored): the template is copied to "." and the repo is named
  after the directory;
- non-empty directory: the template is copied to ./<repo-name> (asked for if not given).

With --staging, pull requests carrying the `staging-deploy` label deploy to a `staging` environment:
- --staging / --staging shared: one extra staging workspace, shared by all pull requests;
- --staging per-pr: a throwaway workspace per pull request, named after its number. It needs your
  user-level key as a repository secret, because workspace keys cannot create workspaces.
Without it, only merges to `main` deploy.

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
# dlt environment -> prefix of its GitHub secret (`<prefix>_API_KEY`) and variable (`<prefix>_WORKSPACE_ID`).
# the staging workflow reads these names.
# `--staging` mode -> the workflow that implements it. The template ships all of them; setup keeps
# the one that was asked for and removes the others (and `.github/scripts` unless per-pr needs it).
STAGING_WORKFLOWS = {
    "shared": ".github/workflows/deploy-staging-shared.yaml",
    "per-pr": ".github/workflows/deploy-staging-per-pr.yaml",
}
PER_PR_SCRIPTS = ".github/scripts"
GITHUB_PREFIX = {"prod": "DLTHUB", "staging": "DLTHUB_STAGING"}
# Pull requests carrying this label deploy to staging; the staging workflows check for it.
STAGING_LABEL = "staging-deploy"
STAGING_SETTINGS = """# settings of profile staging-write, they override config.toml

# a strict environment deploys no dashboard unless asked to
[workspace.environment.staging]
deploy_dashboard = true
"""
# Files the template must ship itself: `dlthub init` does not generate them, and `dlthub deploy` needs them.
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


def run(*cmd: str, input: str | None = None, cwd: Path | None = None) -> str:
    """Run a command and return its stripped stdout; raise `SetupError` if it exits non-zero."""
    r = subprocess.run(cmd, input=input, text=True, capture_output=True, check=False, cwd=cwd)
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
    parser.add_argument("--template-dir", type=Path, help="copy the template from this local checkout instead of GitHub (to test changes)")
    parser.add_argument(
        "--staging",
        nargs="?",
        const="shared",
        choices=STAGING_WORKFLOWS,
        help="deploy labelled pull requests to staging: one shared workspace (default) or one workspace per PR",
    )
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


def copy_local_template(source: Path, target: Path) -> None:
    """Copy the files of a local checkout (tracked and untracked, not ignored) into `target`.

    Uncommitted changes are included, which makes it possible to test the template before a commit.
    """
    listing = run("git", "-C", str(source), "ls-files", "--cached", "--others", "--exclude-standard")
    for rel in listing.splitlines():
        file = source / rel
        if file.is_file():  # skip files deleted from the working tree
            (target / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file, target / rel)


def create_repository(name: str, target: Path, public: bool, template_dir: Path | None = None) -> tuple[str, str]:
    """Create the GitHub repository and check out its default branch in `target`.

    The repository comes from the template on GitHub, or is created empty and filled from
    `template_dir` when given. Return the `owner/repo` slug and the default branch name.
    Also exports GH_REPO so later `gh` calls target the new repository.
    """
    log.info("\n==> creating %s from %s", name, template_dir or TEMPLATE)
    visibility = "--public" if public else "--private"
    from_template = [] if template_dir else ["--template", TEMPLATE]
    url = run("gh", "repo", "create", name, visibility, *from_template).split()[-1]
    slug = url.removeprefix("https://github.com/")
    os.environ["GH_REPO"] = slug

    target.mkdir(exist_ok=True)
    os.chdir(target)
    run("git", "init", "--quiet")
    run("git", "remote", "add", "origin", f"{url}.git")
    if template_dir:  # the new repository is empty: there is no branch to fetch
        branch = "main"
        copy_local_template(template_dir.resolve(), target)
        run("git", "checkout", "--quiet", "-B", branch)
    else:
        wait_for_template()
        run("git", "fetch", "--quiet", "origin")
        branch = run("git", "ls-remote", "--symref", "origin", "HEAD").split()[1].removeprefix("refs/heads/")
        run("git", "checkout", "--quiet", "-B", branch, f"origin/{branch}")
    log.info("Repository: %s", slug)
    return slug, branch


def prune_template(staging: str | None, root: Path = Path(".")) -> None:
    """Remove the workflows (and helper scripts) of the staging modes that were not asked for."""
    unused = [wf for mode, wf in STAGING_WORKFLOWS.items() if mode != staging]
    for path in unused:
        (root / path).unlink(missing_ok=True)
    if staging != "per-pr":
        shutil.rmtree(root / PER_PR_SCRIPTS, ignore_errors=True)


def scaffold_cmd(spec: str = "dlt[hub]") -> list[str]:
    """Build the `dlthub init` command line; `spec` is the package that provides `dlthub`.

    Not `dlthub-init`: that wrapper always configures a coding agent, and fails when it detects
    several of them. The project needs no agent files. `dlthub init` configures none by default.
    --yes merges into the template's `.gitignore` without prompting (so secrets stay ignored);
    syncing the dependencies is left to CI.
    """
    return ["uvx", "--from", spec, "dlthub", "--yes", "--disable-telemetry", "init"]


def scaffold(root: Path = Path("."), spec: str = "dlt[hub]") -> None:
    """Run `dlthub init` in `root` and check that the files `dlthub deploy` needs exist."""
    log.info("\n==> scaffolding the project (dlthub init)")
    subprocess.run(scaffold_cmd(spec), check=True, cwd=root)
    missing = [f for f in (*REQUIRED_FILES, "pyproject.toml") if not (root / f).is_file()]
    if missing:
        raise SetupError(f"missing after scaffolding: {', '.join(missing)}")


def add_staging_environment(root: Path = Path(".")) -> None:
    """Declare the strict `staging` environment (write and read profiles) in the scaffolded project.

    `dlthub init` refuses to run in a project that already has `.dlt/.workspace`, so this cannot be
    part of the template. The commands ask for confirmation, hence the input.
    """
    log.info("\n==> declaring the staging environment")
    dlthub = ("uv", "run", "dlthub", "profile")
    run(*dlthub, "add-environment", "staging", input="y\n", cwd=root)
    run(*dlthub, "add", "staging-read", "--access", "read", "--environment", "staging", input="y\n", cwd=root)
    (root / ".dlt" / "staging-write.config.toml").write_text(STAGING_SETTINGS)


def unique_names(base: str, taken: set[str], suffixes: list[str]) -> list[str]:
    """Return `base<suffix>` for each suffix, or `base-2<suffix>`, `base-3<suffix>`... for the first
    counter that makes every name free (so a pair of workspaces stays recognisable).
    """
    counters = itertools.chain([""], (f"-{i}" for i in itertools.count(2)))
    candidates = ([f"{base}{c}{suffix}" for suffix in suffixes] for c in counters)
    return next(names for names in candidates if not taken & set(names))


def create_workspaces(key: str, repo_name: str, environments: list[str]) -> tuple[str, dict[str, object]]:
    """Create one dltHub workspace per environment; return the organization id and `{environment: workspace}`.

    Workspaces are named after the repo (`-staging` is appended for staging) and made unique.
    """
    log.info("\n==> dltHub workspace(s)")
    suffixes = ["" if env == "prod" else f"-{env}" for env in environments]
    with dlthub_sdk.connect(token=key) as rt:
        orgs = list(rt.organizations.list())
        if len(orgs) != 1:
            raise SetupError(f"the key belongs to {len(orgs)} organizations; expected exactly 1")
        org_id = orgs[0].id
        taken = {w.name for w in rt.workspaces.list(organization_id=org_id)}
        names = unique_names(repo_name, taken, suffixes)  # rename them later in the dashboard
        workspaces = {
            env: rt.workspaces.create(name=name, description="Deployed by GitHub Actions", organization_id=org_id)
            for env, name in zip(environments, names, strict=True)
        }
    log.info("created workspace(s): %s", ", ".join(names))
    return org_id, workspaces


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


def configure_github(key: str, org_id: str, workspaces: dict[str, object], staging: str | None = None) -> None:
    """Configure the repository for CI.

    A CI key per workspace becomes a repository secret and its id a variable. `per-pr` staging
    also stores the user-level `key`, because creating a workspace per pull request is not
    allowed with a workspace key.
    """
    log.info("\n==> GitHub configuration")
    run("gh", "variable", "set", "DLTHUB_ORGANIZATION_ID", "--body", org_id)
    if staging == "per-pr":
        run("gh", "secret", "set", "DLTHUB_USER_API_KEY", input=key)
    for env, ws in workspaces.items():
        prefix = GITHUB_PREFIX[env]
        run("gh", "secret", "set", f"{prefix}_API_KEY", input=create_ci_key(key, ws.id, ws.name))
        run("gh", "variable", "set", f"{prefix}_WORKSPACE_ID", "--body", ws.id)
    if staging:
        run("gh", "label", "create", STAGING_LABEL, "--force", "--description", "Deploy this pull request to the staging workspace")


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
    """Set up a new repository, dltHub workspace(s) and CI/CD end to end."""
    configure_logging()
    args = parse_args()
    environments = ["prod", "staging"] if args.staging == "shared" else ["prod"]
    try:
        key = check_prerequisites()
        name, target = resolve_target(args.repo_name, Path.cwd())
        slug, branch = create_repository(name, target, public=args.public, template_dir=args.template_dir)
        prune_template(args.staging)
        scaffold()
        if args.staging:
            add_staging_environment()
        org_id, workspaces = create_workspaces(key, slug.split("/")[1], environments)
        configure_github(key, org_id, workspaces, args.staging)
        push(branch)
    except SetupError as e:
        log.error("setup failed: %s", e)
        sys.exit(1)
    log.info("\nDone. Workspace(s): %s (rename them in the dashboard if you like).", ", ".join(w.name for w in workspaces.values()))
    log.info("Deploy: https://github.com/%s/actions", slug)
    if args.staging == "per-pr":
        log.info("Keep your user-level API key: CI uses it (secret DLTHUB_USER_API_KEY) to create PR workspaces.")


if __name__ == "__main__":
    main()
