"""The release pipeline stamps its policy on the staged client and service."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

ROOT = Path(__file__).resolve().parent.parent


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_release_paths_always_select_official_even_when_unsigned():
    workflow = read(".github/workflows/release.yml")
    assert "  STARDIVE_EDITION: official" in workflow.split("\njobs:", 1)[0]
    checks = [line for line in workflow.splitlines() if line.strip().startswith("scripts/check_dmg.sh")]
    assert checks and all("--expected-edition official" in line for line in checks)
    signed = read("scripts/build_signed_dmg.sh")
    assert "export STARDIVE_EDITION=official" in signed
    assert "--expected-edition official" in signed
    bundle = read("app/scripts/bundle.sh")
    assert 'EDITION="${STARDIVE_EDITION:-opensource}"' in bundle
    assert bundle.index('StarDiveEdition -string "$EDITION"') < bundle.index("sign --force --options runtime")
    for path in (
        "scripts/dmg_brain.py",
        "clients/windows/packaging/build-msi.ps1",
        "clients/windows-app/build.ps1",
    ):
        assert "stage_edition.py" in read(path), path


def test_full_release_keeps_the_windows_desktop_version_separate():
    workflow = read(".github/workflows/release.yml")
    desktop = workflow.split("\n  windows-desktop:", 1)[1].split("\n  publish-oss:", 1)[0]
    lines = [line.strip().split() for line in desktop.splitlines()]
    (build,) = [line for line in lines if line[:1] == ["clients/windows-app/build.ps1"]]
    (package,) = [line for line in lines if line[:1] == ["windows-ui/package.ps1"]]
    # Use the checked desktop Cargo and NSIS defaults, not the mainline MSI version.
    assert "-version" not in [arg.lower() for arg in build]
    assert "-captionversion" not in [arg.lower() for arg in package]
    assert package[package.index("-CaptionOutput") + 1] == "out/StarDive-windows-x64.exe"
    assert "clients/windows/packaging/build-msi.ps1 -HostPython python -Version $version" in workflow


def test_official_dmg_lock_and_smoke_strip_mlx_and_huggingface():
    from scripts import dmg_brain

    oss_pins = dmg_brain.check_target_lock("macos")
    official_pins = dmg_brain.check_target_lock("macos-official")
    excluded = {
        "filelock",
        "fsspec",
        "hf-xet",
        "httpcore2",
        "httpx2",
        "huggingface-hub",
        "mlx",
        "mlx-metal",
        "mlx-qwen3-asr",
        "pyyaml",
        "regex",
        "tqdm",
        "truststore",
    }
    assert excluded <= set(oss_pins)
    assert not (excluded & set(official_pins))
    assert {"sherpa-onnx", "sherpa-onnx-core", "numpy", "packaging"} <= set(official_pins)

    oss_smoke = dmg_brain.smoke_code(official=False)
    official_smoke = dmg_brain.smoke_code(official=True)
    assert "mlx_qwen3_asr" in oss_smoke
    assert "import " in official_smoke and "mlx_qwen3_asr" not in official_smoke.split(";", 1)[0]
    assert "official DMG must not ship local-ASR MLX/HF modules" in official_smoke
    assert "official DMG must not ship MLX or HuggingFace local-ASR wheels" in read("scripts/check_dmg.sh")


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
def test_local_and_official_app_targets_are_distinct():
    def dry_run(target):
        return subprocess.run(["make", "-n", target], cwd=ROOT, capture_output=True, text=True, check=True).stdout

    for target in ("app", "app-adhoc", "app-debug", "dmg"):
        assert "STARDIVE_EDITION=official" not in dry_run(target)
    assert "STARDIVE_EDITION=official" in dry_run("app-signed")


def test_invalid_edition_fails_before_building():
    if sys.platform == "win32":
        pytest.skip("macOS shell script")
    result = subprocess.run(
        ["sh", "app/scripts/bundle.sh"],
        cwd=ROOT,
        env={"STARDIVE_EDITION": "offical", "PATH": os.defpath},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2 and "STARDIVE_EDITION" in result.stderr


@pytest.mark.parametrize("official", [False, True])
def test_staged_edition_survives_environment_and_hotfix(tmp_path, official):
    # Exercise the actual staging helper and bootstrapper with isolated package copies.
    site = tmp_path / "site-packages"
    source = ROOT / "src" / "freefall"
    package = site / "freefall"
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(source, package, ignore=ignore)
    boot = tmp_path / "boot.py"
    shutil.copyfile(ROOT / "scripts" / "brain_boot.py", boot)
    env = os.environ.copy()
    env.pop("STARDIVE_EDITION", None)
    if official:
        env["STARDIVE_EDITION"] = "official"

    def run(script: Path, *args: str) -> str:
        launcher = (
            "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
            "sys.argv.pop(0); runpy.run_path(sys.argv[0], run_name='__main__')"
        )
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", launcher, str(site), str(script), *args],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    run(ROOT / "scripts" / "stage_edition.py", str(package))
    assert (package / "build-edition.txt").read_text(encoding="ascii").strip() == (
        "official" if official else "opensource"
    )
    env["STARDIVE_EDITION"] = "opensource"
    # Verify the service's actual launch policy as well as its version label.
    # No credentials, sockets or model calls are needed for config resolution.
    env = {k: v for k, v in env.items() if not k.startswith("FREEFALL_") and not k.endswith("_API_KEY")}
    env["FREEFALL_EXIT_WITH_APP"] = "1"
    config = tmp_path / "empty.toml"
    config.write_text("", encoding="utf-8")
    probe = tmp_path / "probe.py"
    probe.write_text(
        """import os
from pathlib import Path
from freefall import cli
from freefall.config import ConfigError
from freefall.raixis_auth import is_official_build

for spec in ("ollama:vision", "openai:fixture"):
    args = cli.build_parser().parse_args([
        "serve", "--config", str(Path(__file__).with_name("empty.toml")), "--app-provider", spec
    ])
    try:
        cfg = cli._command_config(args)
    except ConfigError as exc:
        assert is_official_build() and cli.raixis_auth.RAIXIS_ONLY_ERROR in str(exc), exc
    else:
        assert not is_official_build() and cfg.provider == spec
print(is_official_build(), os.getenv("STARDIVE_PATCH_VERSION", "bundled"))
""",
        encoding="utf-8",
    )
    patches = tmp_path / "patches"
    assert run(boot, "--patch-root", str(patches), str(probe)) == f"{official} bundled"

    # Pure-Python updates carry no marker. The installed edition must still win.
    overlay_root = patches / "versions/1.0.0.1"
    shutil.copytree(source, overlay_root / "freefall", ignore=ignore)
    manifest = {"freefall": {"version": "1.0.0"}, "deps_sha256": "1" * 64}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    # Sign the synthetic overlay so brain_boot.py's boot-time signature and full-tree
    # integrity checks verify it end to end.
    verified_dir = patches / "verified/1.0.0.1"
    verified_dir.mkdir(parents=True)
    archive_name = "stardive-brain-1.0.0.1.tar.gz"
    archive_path = verified_dir / archive_name
    with tarfile.open(archive_path, "w:gz") as tf:
        for file_path in sorted((overlay_root / "freefall").rglob("*")):
            if file_path.is_file():
                tf.add(file_path, arcname=file_path.relative_to(overlay_root).as_posix())
    archive_bytes = archive_path.read_bytes()
    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode("ascii")
    (tmp_path / "update_keys.json").write_text(
        json.dumps({"schema": 1, "keys": [{"id": "test", "ed25519": pub_b64}]}),
        encoding="utf-8",
    )
    hotfix_manifest = {
        "schema": 1,
        "version": "1.0.0.1",
        "tag": "v1.0.0.1",
        "min_shell_version": "1.0.0",
        "deps_sha256": {
            "macos-arm64": manifest["deps_sha256"],
            "windows-x64": manifest["deps_sha256"],
            "linux-x64": manifest["deps_sha256"],
        },
        "asset": {
            "name": archive_name,
            "sha256": hashlib.sha256(archive_bytes).hexdigest(),
            "size": len(archive_bytes),
        },
    }
    raw_manifest = (json.dumps(hotfix_manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (verified_dir / "stardive-hotfix.json").write_bytes(raw_manifest)
    sig_b64 = base64.b64encode(priv.sign(raw_manifest)).decode("ascii")
    (verified_dir / "stardive-hotfix.json.sig").write_text(sig_b64 + "\n", encoding="utf-8")

    active = {
        "schema": 1,
        "base_version": "1.0.0",
        "patch_version": "1.0.0.1",
        "deps_sha256": manifest["deps_sha256"],
        "path": "versions/1.0.0.1",
    }
    (patches / "active.json").write_text(json.dumps(active), encoding="utf-8")
    assert run(boot, "--patch-root", str(patches), str(probe)) == f"{official} 1.0.0.1"
