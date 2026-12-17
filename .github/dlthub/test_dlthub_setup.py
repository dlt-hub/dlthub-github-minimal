"""Guards against `dlthub init` / `dlthub deploy` changes breaking the setup script.

Run these manually before each release (there is no CI for them). They need network access
(to fetch `dlt[hub]`) and `uv`, but no dltHub login. The script's own dependencies must be
installed, hence the `--with` packages:

    uv run --with pytest --with dlthub-client --with httpx pytest .github/dlthub

`DLT_HUB_SPEC` pins the package that provides `dlthub` (default `dlt[hub]`, i.e. the latest release),
for example `DLT_HUB_SPEC='dlt[hub]==1.33.0'`.
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import dlthub_setup as setup_script  # pytest puts this directory on sys.path
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))
import pr_workspace

SPEC = os.environ.get("DLT_HUB_SPEC", "dlt[hub]")


@pytest.fixture
def project(tmp_path):
    for f in (*setup_script.REQUIRED_FILES, ".gitignore"):  # the template's own .gitignore must be merged into
        src = ROOT / f
        shutil.copytree(src, tmp_path / f) if src.is_dir() else shutil.copy(src, tmp_path / f)
    return tmp_path


def test_template_ships_required_files():
    for f in setup_script.REQUIRED_FILES:
        assert (ROOT / f).is_file(), f


def test_init_accepts_our_flags(tmp_path):
    """Catches removed/renamed flags (e.g. `--merge`)."""
    r = subprocess.run([*setup_script.scaffold_cmd(SPEC), "--dry-run"], capture_output=True, text=True, check=False, cwd=tmp_path)
    assert r.returncode == 0, r.stderr


def test_scaffold_keeps_template_and_deploy_is_ready(project):
    before = {f: (project / f).read_text() for f in setup_script.REQUIRED_FILES}
    setup_script.scaffold(project, SPEC)
    assert {f: (project / f).read_text() for f in setup_script.REQUIRED_FILES} == before
    assert (project / "pyproject.toml").is_file()
    assert (project / ".dlt").is_dir()
    # `dlthub deploy` can resolve requirements (needs no login) and the manifest module imports
    r = subprocess.run(["uv", "run", "dlthub", "deploy", "--show-requirements"],
                       cwd=project, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run(["uv", "run", "python", "-c", "import __deployment__"],
                       cwd=project, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr


def test_push_removes_setup_files(tmp_path, monkeypatch):
    """The generated repo must not ship the template's setup files."""
    setup_dir = tmp_path / ".github" / "dlthub"
    setup_dir.mkdir(parents=True)
    (setup_dir / "dlthub_setup.py").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(setup_script, "run", lambda *a, **k: "")  # no git
    setup_script.push("main")
    assert not setup_dir.exists()


def test_unique_names_keeps_pairs_together():
    unique = setup_script.unique_names
    assert unique("app", set(), ["", "-staging"]) == ["app", "app-staging"]
    assert unique("app", {"app"}, [""]) == ["app-2"]
    assert unique("app", {"app-staging"}, ["", "-staging"]) == ["app-2", "app-2-staging"]


def _workflow(name: str) -> str:
    return (ROOT / ".github" / "workflows" / name).read_text()


def test_workflows_use_the_names_setup_creates():
    """The workflows and the setup script must agree on secret and variable names."""
    prod = _workflow("deploy-prod.yaml")
    for name in ("secrets.DLTHUB_API_KEY", "vars.DLTHUB_WORKSPACE_ID", "vars.DLTHUB_ORGANIZATION_ID"):
        assert name in prod
    prefix = setup_script.GITHUB_PREFIX["staging"]
    shared = _workflow("deploy-staging-shared.yaml")
    assert f"secrets.{prefix}_API_KEY" in shared and f"vars.{prefix}_WORKSPACE_ID" in shared
    per_pr = _workflow("deploy-staging-per-pr.yaml")
    assert "secrets.DLTHUB_USER_API_KEY" in per_pr and ".github/scripts/pr_workspace.py" in per_pr
    for workflow in (shared, per_pr):
        assert setup_script.STAGING_LABEL in workflow
        assert "--environment staging" in workflow


def test_every_staging_mode_has_a_workflow():
    for path in setup_script.STAGING_WORKFLOWS.values():
        assert (ROOT / path).is_file(), path
    assert (ROOT / setup_script.PER_PR_SCRIPTS / "pr_workspace.py").is_file()


@pytest.mark.parametrize(
    ("staging", "kept"),
    [
        (None, {"deploy-prod.yaml"}),
        ("shared", {"deploy-prod.yaml", "deploy-staging-shared.yaml"}),
        ("per-pr", {"deploy-prod.yaml", "deploy-staging-per-pr.yaml"}),
    ],
)
def test_prune_template_keeps_only_the_requested_mode(tmp_path, staging, kept):
    shutil.copytree(ROOT / ".github" / "workflows", tmp_path / ".github" / "workflows")
    shutil.copytree(ROOT / ".github" / "scripts", tmp_path / ".github" / "scripts")
    setup_script.prune_template(staging, tmp_path)
    assert {p.name for p in (tmp_path / ".github" / "workflows").iterdir()} == kept
    assert (tmp_path / ".github" / "scripts").exists() == (staging == "per-pr")


def test_staging_environment(project):
    setup_script.scaffold(project, SPEC)
    setup_script.add_staging_environment(project)
    workspace = (project / ".dlt" / ".workspace").read_text()
    assert re.search(r"^  staging:\n    strict_access: true", workspace, re.MULTILINE)
    assert "staging-write" in workspace and "staging-read" in workspace
    assert "deploy_dashboard = true" in (project / ".dlt" / "staging-write.config.toml").read_text()
    # the secrets of the profiles must not be committed
    r = subprocess.run(["git", "init", "-q"], cwd=project, check=False)
    ignored = subprocess.run(
        ["git", "check-ignore", ".dlt/staging-write.secrets.toml"], cwd=project, capture_output=True, text=True, check=False
    )
    assert r.returncode == 0 and ignored.returncode == 0


def test_copy_local_template_includes_uncommitted_files(tmp_path):
    source, target = tmp_path / "src", tmp_path / "dst"
    source.mkdir(), target.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=source, check=True)
    (source / ".gitignore").write_text("ignored.txt\n")
    (source / "tracked.py").write_text("1")
    subprocess.run(["git", "add", "."], cwd=source, check=True)
    (source / "untracked.py").write_text("2")
    (source / "ignored.txt").write_text("3")
    (source / "sub").mkdir()
    (source / "sub" / "nested.py").write_text("4")
    setup_script.copy_local_template(source, target)
    copied = {str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()}
    assert copied == {".gitignore", "tracked.py", "untracked.py", "sub/nested.py"}


def test_scaffold_configures_no_coding_agent(project):
    """Several installed agents must not break setup, and no agent files are needed."""
    setup_script.scaffold(project, SPEC)
    for agent_path in (".agents", ".claude", ".codex", ".cursor", ".codexignore"):
        assert not (project / agent_path).exists(), agent_path


class FakeWorkspace:
    def __init__(self, id, name, conflict=False):
        self.id, self.name, self.conflict, self.archived = id, name, conflict, False

    def archive(self):
        if self.conflict:
            raise pr_workspace.dlthub_sdk.Conflict("a job run is active")
        self.archived = True


class FakeRuntime:
    """Stands in for `dlthub_sdk.connect(...)`: `workspaces.list` yields live workspaces only."""

    def __init__(self, *workspaces):
        self.items = list(workspaces)
        self.workspaces = self

    def list(self, organization_id):
        return [w for w in self.items if not w.archived]

    def create(self, name, description, organization_id):
        ws = FakeWorkspace(f"id-{len(self.items)}", name)
        self.items.append(ws)
        return ws


def test_pr_workspace_is_created_once_per_pr():
    rt = FakeRuntime(FakeWorkspace("id-a", "app-pr-1"))
    assert pr_workspace.ensure_workspace(rt, "org", "app-pr-1").id == "id-a"  # reused on the next push
    created = pr_workspace.ensure_workspace(rt, "org", "app-pr-2")
    assert created.name == "app-pr-2" and len(rt.items) == 2
    assert pr_workspace.ensure_workspace(rt, "org", "app-pr-2") is created  # concurrent PRs do not collide


def test_pr_workspace_archive():
    rt = FakeRuntime(FakeWorkspace("id-a", "app-pr-1"), FakeWorkspace("id-b", "app-pr-2", conflict=True))
    assert pr_workspace.archive_workspace(rt, "org", "app-pr-1")
    assert rt.items[0].archived
    assert not pr_workspace.archive_workspace(rt, "org", "app-pr-1")  # already gone: not an error
    assert not pr_workspace.archive_workspace(rt, "org", "app-pr-2")  # refused (active run): not fatal
    assert not rt.items[1].archived
    assert not pr_workspace.archive_workspace(rt, "org", "app-pr-9")  # never deployed


def test_staging_flag_modes():
    parse = setup_script.parse_args
    assert parse([]).staging is None
    assert parse(["--staging"]).staging == "shared"
    assert parse(["--staging", "per-pr"]).staging == "per-pr"
    with pytest.raises(SystemExit):
        parse(["--staging", "bogus"])
