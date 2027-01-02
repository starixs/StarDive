"""One version for a release: every copy matches pyproject.toml, and the Release
workflow refuses a tag that does not. A copy that lags makes a release that
reports the wrong version (stardive --version, the MSI, the Mac updater)."""

from __future__ import annotations

import plistlib
import re
import shutil
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

import freefall

ROOT = Path(__file__).resolve().parents[1]
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def test_the_version_is_a_release_version():
    assert re.fullmatch(r"\d+\.\d+\.\d+", VERSION), VERSION


def test_the_package_reports_it():
    assert freefall.__version__ == VERSION


def test_the_client_crates_and_their_lock_entries_carry_it():
    cargo = tomllib.loads((ROOT / "clients" / "Cargo.toml").read_text(encoding="utf-8"))
    assert cargo["workspace"]["package"]["version"] == VERSION
    lock = tomllib.loads((ROOT / "clients" / "Cargo.lock").read_text(encoding="utf-8"))
    ours = {p["name"]: p["version"] for p in lock["package"] if p["name"].startswith("freefall-") and "source" not in p}
    assert ours, "no workspace crates in Cargo.lock"
    assert {name: VERSION for name in ours} == ours


def test_bump_updates_local_packages_in_the_desktop_lock(tmp_path):
    desktop = Path("clients/windows-app/src-tauri")
    for file in (
        "scripts/bump_version.py",
        "pyproject.toml",
        "src/freefall/__init__.py",
        "clients/Cargo.toml",
        "clients/Cargo.lock",
        "clients/windows/packaging/build-msi.ps1",
        "clients/windows/packaging/check-msi.ps1",
        desktop / "Cargo.toml",
        desktop / "Cargo.lock",
        desktop / "tauri.conf.json",
        "windows-ui/Setup.nsi",
    ):
        target = tmp_path / file
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / file, target)

    cmd = [sys.executable, "-I", "scripts/bump_version.py"]
    lock = tmp_path / desktop / "Cargo.lock"
    # A registry package sharing a release name is not a local path dependency.
    with lock.open("a", encoding="utf-8") as f:
        for name in ("stardive-desktop", "freefall-protocol"):
            f.write(f'\n[[package]]\nname = "{name}"\nversion = "9.9.9"\nsource = "registry+fixture"\n')
        f.write('\n[[package]]\nname = "stardive-desktop"\nversion = "8.8.8"\nsource="git+fixture"\n')
    before = tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
    subprocess.run([*cmd, "1.2.3"], cwd=tmp_path, check=True)
    mainline = tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
    for old, new in zip(before, mainline, strict=True):
        ours = "source" not in old and old["name"].startswith("freefall-")
        assert new == (dict(old, version="1.2.3") if ours else old)
    subprocess.run([*cmd, "--check"], cwd=tmp_path, check=True)

    subprocess.run([*cmd, "--windows", "2.3.4"], cwd=tmp_path, check=True)
    after = tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
    for old, new in zip(mainline, after, strict=True):
        ours = "source" not in old and old["name"] == "stardive-desktop"
        assert new == (dict(old, version="2.3.4") if ours else old)
    subprocess.run([*cmd, "--check"], cwd=tmp_path, check=True)

    pin = 'name = "freefall-protocol"\nversion = "1.2.3"'
    text = lock.read_text(encoding="utf-8")
    assert pin in text
    lock.write_text(text.replace(pin, pin.replace("1.2.3", "1.2.2"), 1), encoding="utf-8")
    failed = subprocess.run([*cmd, "--check"], cwd=tmp_path, capture_output=True, text=True)
    assert failed.returncode == 1 and "clients/windows-app/src-tauri/Cargo.lock" in failed.stderr

    # Even a matching registry version cannot replace the local desktop package.
    missing = text.replace('name = "stardive-desktop"', 'name = "other-local"', 1)
    namesake = 'name = "stardive-desktop"\nversion = "9.9.9"'
    assert namesake in missing
    lock.write_text(missing.replace(namesake, namesake.replace("9.9.9", "2.3.4"), 1), encoding="utf-8")
    failed = subprocess.run([*cmd, "--check"], cwd=tmp_path, capture_output=True, text=True)
    assert failed.returncode == 1 and "clients/windows-app/src-tauri/Cargo.lock" in failed.stderr
    tracked = [tmp_path / desktop / "Cargo.toml", tmp_path / desktop / "tauri.conf.json", lock]
    saved = [p.read_bytes() for p in tracked]
    failed = subprocess.run([*cmd, "--windows", "3.4.5"], cwd=tmp_path, capture_output=True, text=True)
    assert failed.returncode == 1 and "clients/windows-app/src-tauri/Cargo.lock" in failed.stderr
    assert [p.read_bytes() for p in tracked] == saved


@pytest.mark.parametrize(
    "broken",
    [
        "clients/windows-app/src-tauri/tauri.conf.json",
        "clients/windows-app/src-tauri/Cargo.lock",
        "windows-ui/Setup.nsi",
    ],
)
def test_windows_version_validation_precedes_writes(tmp_path, broken):
    for name in (
        "scripts/bump_version.py",
        "clients/windows-app/src-tauri/Cargo.toml",
        "clients/windows-app/src-tauri/tauri.conf.json",
        "clients/windows-app/src-tauri/Cargo.lock",
        "windows-ui/Setup.nsi",
    ):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    file = tmp_path / broken
    if file.name == "Cargo.lock":
        # The target package is intact, but a later entry cannot be parsed.
        with file.open("a", encoding="utf-8") as f:
            f.write('\n[[package]]\nname = "unrelated"\nversion =\n')
    else:
        file.write_text("{}", encoding="utf-8")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = subprocess.run(
        [sys.executable, "-I", "scripts/bump_version.py", "--windows", "2.3.4"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1 and Path(broken).name in result.stderr
    assert {p: p.read_bytes() for p in before} == before


def test_the_mac_app_carries_it():
    plist = ROOT / "app" / "Resources" / "StarDive-Info.plist"
    if not plist.exists():
        pytest.skip("no Mac app in this tree")
    assert plistlib.loads(plist.read_bytes())["CFBundleShortVersionString"] == VERSION


def test_the_mac_app_shows_it_in_settings():
    swift = ROOT / "app" / "Sources" / "FreefallCore" / "Protocol.swift"
    if not swift.exists():
        pytest.skip("no Mac app in this tree")
    text = swift.read_text(encoding="utf-8")
    assert re.findall(r'public static let version = "([^"]+)"', text) == [VERSION]
    # The hello's client name carries MAJOR.MINOR only.
    major_minor = ".".join(VERSION.split(".")[:2])
    assert re.findall(r'public static let clientName = "StarDive\.app/([^"]+)"', text) == [major_minor]


def test_the_msi_build_defaults_to_it():
    script = (ROOT / "clients" / "windows" / "packaging" / "build-msi.ps1").read_text(encoding="utf-8")
    m = re.search(r'\[string\] \$Version = "([^"]+)"', script)
    assert m and m.group(1) == VERSION


def test_the_msi_check_example_names_it():
    script = (ROOT / "clients" / "windows" / "packaging" / "check-msi.ps1").read_text(encoding="utf-8")
    assert re.findall(r"out/StarDive-(\d+\.\d+\.\d+)-x64\.msi", script) == [VERSION]


def test_the_release_workflow_refuses_a_tag_for_another_version():
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    job = re.search(r"(?ms)^  version:\n(.*?)(?=^  [\w-]+:\n)", text)
    assert job, "no version job in release.yml"
    assert "pyproject.toml" in job.group(1) and "GITHUB_REF_NAME" in job.group(1)
    for build in ("dmg", "msi"):
        m = re.search(rf"(?ms)^  {build}:\n(.*?)(?=^  [\w-]+:\n)", text)
        assert m and re.search(r"^    needs: \[?version\]?$", m.group(1), re.M), f"{build} must need version"


@pytest.mark.parametrize(
    ("version", "tag", "mode"),
    [("1.2.3", "v1.2.3", "macos"), ("1.2.4", "v1.2.4", "full"), ("1.2.3", "v1.2.3.1", "hotfix")],
)
def test_macos_release_scope_is_limited_to_the_selected_installer_tag(tmp_path, monkeypatch, version, tag, mode):
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    classify = workflow.split("python3 - <<'PY'\n", 1)[1].split("\n          PY", 1)[0]
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nversion = "{version}"\n[tool.stardive.release]\nmacos-only = ["1.2.3"]\n'
    )
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF_NAME", tag)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    subprocess.run([sys.executable, "-I", "-c", textwrap.dedent(classify)], cwd=tmp_path, check=True)
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert values["mode"] == mode and values["tag"] == tag
    for job in ("msi", "windows-desktop"):
        assert (
            f"  {job}:\n    name: {job}\n    needs: version\n    if: needs.version.outputs.mode == 'full'\n" in workflow
        )


def test_bump_version_bundle_build_number_is_monotonic_and_check_passes(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("bump_version", ROOT / "scripts" / "bump_version.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.bundle_build_number("0.0.26") == "26"
    assert mod.bundle_build_number("0.1.0") == "100"
    assert int(mod.bundle_build_number("0.1.0")) > int(mod.bundle_build_number("0.0.99"))
    assert int(mod.bundle_build_number("1.0.0")) > int(mod.bundle_build_number("0.99.99"))
    assert mod.check_versions(ROOT) == []

    # Synthetic repo with drifted files is caught by check_versions().
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.1.0"\n', encoding="utf-8")
    (tmp_path / "src/freefall").mkdir(parents=True)
    (tmp_path / "src/freefall/__init__.py").write_text('__version__ = "0.0.26"\n', encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "StarDive 0.1.0 ![Release](https://img.shields.io/badge/Release-v0.0.22-blue)\n", encoding="utf-8"
    )
    (tmp_path / "app/Resources").mkdir(parents=True)
    (tmp_path / "app/Resources/StarDive-Info.plist").write_bytes(
        plistlib.dumps({"CFBundleShortVersionString": "0.1.0", "CFBundleVersion": "0"})
    )
    (tmp_path / "clients/windows-app/src-tauri").mkdir(parents=True)
    (tmp_path / "clients/windows-app/src-tauri/Cargo.lock").write_text(
        '[[package]]\nname = "stardive-desktop"\nversion = "0.1.0"\n\n'
        '[[package]]\nname = "freefall-client-core"\nversion = "0.0.27"\n',
        encoding="utf-8",
    )
    problems = mod.check_versions(tmp_path)
    assert "src/freefall/__init__.py" in problems
    assert "README.md" in problems
    assert "app/Resources/StarDive-Info.plist" in problems
    assert "clients/windows-app/src-tauri/Cargo.lock" in problems


def test_readme_contrib_rocks_cache_buster_tracks_release_version(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("bump_version", ROOT / "scripts" / "bump_version.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    pattern = re.compile(
        r"https://contrib\.rocks/image\?repo=starixs/StarDive[^\"'\s]*&v=(\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?)"
    )
    for name in ("README.md", "README.zh-CN.md"):
        matches = pattern.findall((ROOT / name).read_text(encoding="utf-8"))
        assert matches and all(v == VERSION or v.startswith(f"{VERSION}-") for v in matches), (name, matches)

    base = (
        "StarDive 0.1.0 ![Release](https://img.shields.io/badge/Release-v0.1.0-blue)\n"
        '<img src="https://contrib.rocks/image?repo=starixs/StarDive&max=60&columns=9&v=0.0.29" />\n'
    )
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.1.0"\n', encoding="utf-8")
    (tmp_path / "README.md").write_text(base, encoding="utf-8")
    assert "README.md" in mod.check_versions(tmp_path)

    bumped = mod._bump_doc_versions(base, "0.1.0")
    assert "&v=0.1.0" in bumped and "&v=0.0.29" not in bumped
    (tmp_path / "README.md").write_text(bumped, encoding="utf-8")
    assert "README.md" not in mod.check_versions(tmp_path)

    mid_release = bumped.replace("&v=0.1.0", "&v=0.1.0-2")
    (tmp_path / "README.md").write_text(mid_release, encoding="utf-8")
    assert "README.md" not in mod.check_versions(tmp_path)
    assert "&v=0.1.1" in mod._bump_doc_versions(mid_release, "0.1.1")


def test_windows_desktop_version_tracks_independently_from_mainline(tmp_path):
    import importlib.util
    import json

    spec = importlib.util.spec_from_file_location("bump_version", ROOT / "scripts" / "bump_version.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    tracked = [
        "pyproject.toml",
        "src/freefall/__init__.py",
        "clients/Cargo.toml",
        "clients/Cargo.lock",
        "app/Resources/StarDive-Info.plist",
        "app/Sources/FreefallCore/Protocol.swift",
        "clients/windows/packaging/build-msi.ps1",
        "clients/windows/packaging/check-msi.ps1",
        "clients/windows-app/src-tauri/tauri.conf.json",
        "clients/windows-app/src-tauri/Cargo.toml",
        "clients/windows-app/src-tauri/Cargo.lock",
        "windows-ui/Setup.nsi",
        "README.md",
        "README.zh-CN.md",
        "DOUBAO.zh-CN.md",
        "docs/llms.txt",
    ]
    for rel in tracked:
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes((ROOT / rel).read_bytes())

    initial_win_ver = mod.current_windows_version(tmp_path)
    assert re.fullmatch(r"\d+\.\d+\.\d+", initial_win_ver)

    # 1. Mainline bump must NOT alter Windows desktop version files, while keeping
    # path-dependency `freefall-*` versions in src-tauri/Cargo.lock aligned for `--locked` builds.
    mod.bump("0.1.0", root=tmp_path)
    assert mod.current_version(tmp_path) == "0.1.0"
    assert mod.current_windows_version(tmp_path) == initial_win_ver
    assert (
        json.loads((tmp_path / "clients/windows-app/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))["version"]
        == initial_win_ver
    )
    assert f'!define CAPTION_VERSION "{initial_win_ver}.0"' in (tmp_path / "windows-ui/Setup.nsi").read_text(
        encoding="utf-8"
    )
    lock = tomllib.loads((tmp_path / "clients/windows-app/src-tauri/Cargo.lock").read_text(encoding="utf-8"))
    desktop_vers = [p["version"] for p in lock["package"] if p.get("name") == "stardive-desktop"]
    freefall_vers = [
        p["version"] for p in lock["package"] if p.get("name", "").startswith("freefall-") and "source" not in p
    ]
    assert desktop_vers == [initial_win_ver]
    assert freefall_vers and all(v == "0.1.0" for v in freefall_vers)
    assert mod.check_versions(tmp_path) == []

    # 2. Windows bump must increment Windows desktop files without touching mainline versions.
    mod.bump_windows("0.0.30", root=tmp_path)
    assert mod.current_version(tmp_path) == "0.1.0"
    assert mod.current_windows_version(tmp_path) == "0.0.30"
    assert (
        json.loads((tmp_path / "clients/windows-app/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))["version"]
        == "0.0.30"
    )
    assert '!define CAPTION_VERSION "0.0.30.0"' in (tmp_path / "windows-ui/Setup.nsi").read_text(encoding="utf-8")
    assert "releases/tag/vwindows-0.0.30" in (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "releases/tag/vwindows-0.0.30" in (tmp_path / "README.zh-CN.md").read_text(encoding="utf-8")
    lock2 = tomllib.loads((tmp_path / "clients/windows-app/src-tauri/Cargo.lock").read_text(encoding="utf-8"))
    assert [p["version"] for p in lock2["package"] if p.get("name") == "stardive-desktop"] == ["0.0.30"]
    assert all(
        p["version"] == "0.1.0"
        for p in lock2["package"]
        if p.get("name", "").startswith("freefall-") and "source" not in p
    )
    assert mod.check_versions(tmp_path) == []

    # 3. Drift inside Windows desktop files is still caught by check_versions().
    tauri_conf = tmp_path / "clients/windows-app/src-tauri/tauri.conf.json"
    tauri_conf.write_text(tauri_conf.read_text(encoding="utf-8").replace('"0.0.30"', '"0.0.29"'), encoding="utf-8")
    assert "clients/windows-app/src-tauri/tauri.conf.json" in mod.check_versions(tmp_path)

    nsi = tmp_path / "windows-ui/Setup.nsi"
    nsi.write_text(nsi.read_text(encoding="utf-8").replace("0.0.30.0", "0.0.29.0"), encoding="utf-8")
    assert "windows-ui/Setup.nsi" in mod.check_versions(tmp_path)

    # 4. Windows desktop build script defaults to src-tauri/Cargo.toml, not pyproject.toml.
    build_ps1 = (ROOT / "clients/windows-app/build.ps1").read_text(encoding="utf-8")
    assert '"src-tauri" / "Cargo.toml"' in build_ps1
    assert '["package"]["version"]' in build_ps1

    # 5. CLI rejects conflicting --check / --windows combinations.
    with pytest.raises(SystemExit):
        mod.main(["--check", "--windows"])
    with pytest.raises(SystemExit):
        mod.main(["--windows"])


def test_release_workflow_guards_oss_publish_against_non_tag_dispatch():
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "allow_non_tag_oss:" in workflow
    assert "default: false" in workflow
    for job in ("hotfix", "publish-oss"):
        m = re.search(rf"(?ms)^  {job}:\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow)
        assert m, f"missing {job} job"
        block = m.group(1)
        assert "startsWith(github.ref, 'refs/tags/v')" in block
        assert "inputs.allow_non_tag_oss == true" in block
