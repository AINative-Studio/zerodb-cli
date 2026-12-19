"""Release metadata stays consistent so a published build matches what docs promise.

Refs AINative-Studio/ZeroDB.AINative.Studio#733

`zerodb doctor` landed on main after the 1.0.0 upload to PyPI, but the version
string was never bumped, so the published wheel (1.0.0) has no doctor command
while the docs tell agents to run it. These tests pin:

* one version string, shared by setup.py, the package and `zerodb version`
* a CHANGELOG entry for that version that mentions doctor
* the built wheel actually contains commands/doctor.py
"""
import re
import subprocess
import sys
import zipfile
from pathlib import Path

from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent


def _setup_version() -> str:
    m = re.search(r'version="([^"]+)"', (ROOT / "setup.py").read_text())
    assert m, "setup.py has no version="
    return m.group(1)


def _package_version() -> str:
    m = re.search(r'__version__ = "([^"]+)"', (ROOT / "__init__.py").read_text())
    assert m, "__init__.py has no __version__"
    return m.group(1)


def test_setup_and_package_versions_match():
    assert _setup_version() == _package_version()


def test_version_is_newer_than_the_release_without_doctor():
    major, minor, patch = (int(x) for x in _setup_version().split("."))
    assert (major, minor, patch) > (1, 0, 0)


def test_version_command_reports_the_package_version():
    sys.path.insert(0, str(ROOT))
    from main import app

    result = CliRunner().invoke(app, ["version"])
    assert result.exit_code == 0
    assert _package_version() in result.output


def test_changelog_has_an_entry_for_this_version_mentioning_doctor():
    changelog = (ROOT / "CHANGELOG.md").read_text()
    m = re.search(rf"## \[{re.escape(_setup_version())}\][^\n]*\n(.*?)(?=\n## \[|\Z)", changelog, re.S)
    assert m, f"CHANGELOG.md has no entry for {_setup_version()}"
    assert "doctor" in m.group(1)


def test_built_wheel_ships_the_doctor_command(tmp_path):
    out = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-w", str(tmp_path), str(ROOT)],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    wheels = list(tmp_path.glob("zerodb_cli-*.whl"))
    assert len(wheels) == 1
    assert f"zerodb_cli-{_setup_version()}-" in wheels[0].name
    names = zipfile.ZipFile(wheels[0]).namelist()
    assert "commands/doctor.py" in names
