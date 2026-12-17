"""Guards against `dlthub-init` / `dlthub deploy` changes breaking the setup script.

Run these manually before each release (there is no CI for them). They need network access
(to fetch `dlthub-init`) and `uv`, but no dltHub login. The script's own dependencies must be
installed, hence the `--with` packages:

    uv run --with pytest --with dlthub-client --with httpx pytest .github/dlthub

`DLTHUB_INIT_SPEC` pins a `dlthub-init` version (default `dlthub-init@latest`) and
`DLTHUB_AGENT` picks the coding agent (default `codex`).
"""
import os
import shutil
import subprocess
from pathlib import Path

import dlthub_setup as setup_script  # pytest puts this directory on sys.path
import pytest

ROOT = Path(__file__).resolve().parents[2]

os.environ.setdefault("DLTHUB_AGENT", "codex")  # several agents may be installed on the machine
INIT = os.environ.get("DLTHUB_INIT_SPEC", "dlthub-init@latest")


def _cmd() -> list[str]:
    return [INIT if a == "dlthub-init@latest" else a for a in setup_script.scaffold_cmd()]


@pytest.fixture
def project(tmp_path):
    for f in setup_script.REQUIRED_FILES:
        src = ROOT / f
        shutil.copytree(src, tmp_path / f) if src.is_dir() else shutil.copy(src, tmp_path / f)
    return tmp_path


def test_template_ships_required_files():
    for f in setup_script.REQUIRED_FILES:
        assert (ROOT / f).is_file(), f


def test_init_accepts_our_flags(tmp_path):
    """Catches removed/renamed flags (e.g. `--merge`)."""
    r = subprocess.run([*_cmd()[:-1], "--dry-run", str(tmp_path)], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr


def test_scaffold_keeps_template_and_deploy_is_ready(project):
    before = {f: (project / f).read_text() for f in setup_script.REQUIRED_FILES}
    setup_script.scaffold(project)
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
