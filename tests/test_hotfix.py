"""Offline regression tests for Ed25519-signed brain hot-updates, boot.py isolation,
OSS hotfix publishing, Windows model mirror failover, and packaging parity guards.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from freefall import hotfix, update

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_keypair(tmp_path: Path) -> tuple[Path, Path]:
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    pub_raw = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key_path = tmp_path / "release.pk8.pem"
    key_path.write_bytes(priv_pem)
    if os.name != "nt":
        key_path.chmod(0o600)
    keys_file = tmp_path / "update_keys.json"
    keys_file.write_text(
        json.dumps({"schema": 1, "keys": [{"id": "test", "ed25519": base64.b64encode(pub_raw).decode("ascii")}]}),
        encoding="utf-8",
    )
    return key_path, keys_file


class _StaticMirror:
    def __init__(self, files: dict[str, bytes]):
        self.files = dict(files)
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def __enter__(self) -> _StaticMirror:
        store = self.files

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: ARG002
                pass

            def do_GET(self):
                key = self.path.lstrip("/")
                data = store.get(key)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    spec = rng[6:]
                    start_s, _, end_s = spec.partition("-")
                    start = int(start_s)
                    end = int(end_s) if end_s else len(data) - 1
                    chunk = data[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{start + len(chunk) - 1}/{len(data)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_PUT(self):
                key = self.path.lstrip("/")
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length)
                acl = self.headers.get("x-oss-object-acl", "")
                if acl == "public-read":
                    store[key] = body
                else:
                    store[f"__private__/{key}"] = body
                self.send_response(200)
                self.end_headers()

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()


def test_parse_version4_and_eligibility():
    assert hotfix.parse_version4("0.0.12") == (0, 0, 12, 0)
    assert hotfix.parse_version4("0.0.12.1") == (0, 0, 12, 1)
    assert hotfix.parse_version4("0.0.12.10") > hotfix.parse_version4("0.0.12.2")
    assert hotfix.parse_version4("0.0.13") > hotfix.parse_version4("0.0.12.99")
    for bad in ("", "v0.0.12", "01.0.0", "0.0.12.01", "1.2", "1.2.3.4.5", "0.0.12-beta"):
        with pytest.raises(update.UpdateError):
            hotfix.parse_version4(bad)

    sha = "a" * 64
    manifest = hotfix.HotfixManifest(
        version="0.0.12.1",
        tag="v0.0.12.1",
        published="2026-12-22T00:00:00Z",
        notes_url="https://example.com/notes",
        min_shell_version="0.0.12",
        deps_sha256={"macos-arm64": sha, "windows-x64": "b" * 64},
        asset=hotfix.HotfixAsset(name="stardive-brain-0.0.12.1.tar.gz", sha256="c" * 64, size=1024),
    )
    assert hotfix.is_eligible(
        manifest, shell_version="0.0.12", current_version="0.0.12", platform="macos-arm64", deps_sha256=sha
    ) == (True, "ok")
    assert hotfix.is_eligible(
        manifest, shell_version="0.0.12", current_version="0.0.12.1", platform="macos-arm64", deps_sha256=sha
    ) == (False, "up_to_date")
    ok, reason = hotfix.is_eligible(
        manifest, shell_version="0.0.11", current_version="0.0.11", platform="macos-arm64", deps_sha256=sha
    )
    assert not ok and "shell >=" in reason
    assert hotfix.is_eligible(
        manifest, shell_version="0.0.12", current_version="0.0.12", platform="macos-arm64", deps_sha256="f" * 64
    ) == (False, "dependency_lock_changed")


def test_parse_hotfix_manifest_strict_validation():
    good = {
        "schema": 1,
        "version": "0.0.12.1",
        "tag": "v0.0.12.1",
        "published": "2026-12-22T00:00:00Z",
        "notes_url": "https://www.starixs.com/news/stardive",
        "min_shell_version": "0.0.12",
        "deps_sha256": {"macos-arm64": "a" * 64},
        "asset": {"name": "stardive-brain-0.0.12.1.tar.gz", "sha256": "b" * 64, "size": 512},
    }
    parsed = hotfix.parse_hotfix_manifest(json.dumps(good).encode("utf-8"))
    assert parsed.version == "0.0.12.1"

    for mutator in (
        lambda d: d.update({"extra": 1}),
        lambda d: d.update({"schema": 2}),
        lambda d: d.update({"tag": "v9.9.9"}),
        lambda d: d.update({"min_shell_version": "0.0.12.1"}),
        lambda d: d.update({"notes_url": "https://example.com/notes"}),
        lambda d: d.update({"notes_url": "javascript:alert(1)"}),
        lambda d: d.update({"notes_url": "https://user:pass" + "@github.com/starixs/StarDive"}),
        lambda d: d.update({"deps_sha256": {"macos-arm64": "not-hex"}}),
        lambda d: d["asset"].update({"name": "evil.zip"}),
        lambda d: d["asset"].update({"size": hotfix.MAX_HOTFIX_BYTES + 1}),
    ):
        broken = json.loads(json.dumps(good))
        mutator(broken)
        with pytest.raises(update.UpdateError):
            hotfix.parse_hotfix_manifest(json.dumps(broken).encode("utf-8"))


def test_build_brain_archive_is_deterministic_and_patches_version_only_in_archive(tmp_path):
    orig_init = (ROOT / "src" / "freefall" / "__init__.py").read_text(encoding="utf-8")
    out1 = tmp_path / "a.tar.gz"
    out2 = tmp_path / "b.tar.gz"
    meta1 = hotfix.build_brain_archive(ROOT, out1, "0.0.12.1")
    meta2 = hotfix.build_brain_archive(ROOT, out2, "0.0.12.1")
    assert meta1["sha256"] == meta2["sha256"]
    assert meta1["size"] == meta2["size"] and meta1["files"] > 20
    # Working tree untouched.
    assert (ROOT / "src" / "freefall" / "__init__.py").read_text(encoding="utf-8") == orig_init

    with tarfile.open(out1, "r:gz") as tf:
        names = set(tf.getnames())
        assert "freefall/__init__.py" in names
        assert "freefall/update_keys.json" in names
        assert "freefall/tested_models.json" in names
        assert "freefall/model_picks.json" in names
        assert not any(n.endswith((".pyc", ".so", ".dylib", ".dll", ".pyd")) for n in names)
        patched_init = tf.extractfile("freefall/__init__.py").read().decode("utf-8")
        assert '__version__ = "0.0.12.1"' in patched_init


@pytest.mark.parametrize(
    "kind,name",
    [
        ("symlink", "freefall/evil.py"),
        ("traversal", "../escape.py"),
        ("outside", "other/mod.py"),
        ("binary", "freefall/evil.dylib"),
        ("binary", "freefall/evil.dll"),
        ("binary", "freefall/evil.so"),
    ],
)
def test_extract_brain_archive_refuses_unsafe_entries(tmp_path, kind, name):
    tar_path = tmp_path / "bad.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        init_info = tarfile.TarInfo("freefall/__init__.py")
        init_bytes = b'__version__ = "0.0.12.1"\n'
        init_info.size = len(init_bytes)
        tf.addfile(init_info, io.BytesIO(init_bytes))

        info = tarfile.TarInfo(name)
        if kind == "symlink":
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tf.addfile(info)
        else:
            body = b"bad"
            info.size = len(body)
            tf.addfile(info, io.BytesIO(body))

    with pytest.raises(update.UpdateError):
        hotfix.extract_brain_archive(tar_path, tmp_path / "dest")


@pytest.mark.parametrize(
    "edition, expected_mac",
    [(None, b"source"), ("opensource", b"source"), ("official", b"official"), ("  OFFICIAL  ", b"official")],
)
def test_hotfix_uses_the_same_macos_dependency_lock_as_the_dmg(tmp_path, monkeypatch, edition, expected_mac):
    builder = _load_module("sign_update_manifest", "scripts/sign_update_manifest.py")
    if edition is None:
        monkeypatch.delenv("STARDIVE_EDITION", raising=False)
    else:
        monkeypatch.setenv("STARDIVE_EDITION", edition)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "brain-lock.txt").write_bytes(b"source")
    (scripts / "brain-lock-official.txt").write_bytes(b"official")
    (scripts / "brain-lock-windows.txt").write_bytes(b"windows")
    fixture = tmp_path / "input.txt"
    fixture.write_bytes(b"synthetic metadata input")
    manifest = builder.build_hotfix_manifest(
        version="1.2.3.1", min_shell_version="1.2.3", brain_archive=fixture, root=tmp_path
    )
    assert manifest["deps_sha256"] == {
        "macos-arm64": hashlib.sha256(expected_mac).hexdigest(),
        "windows-x64": hashlib.sha256(b"windows").hexdigest(),
    }


def test_hotfix_explicit_dependencies_take_precedence_over_edition(tmp_path, monkeypatch):
    builder = _load_module("sign_update_manifest", "scripts/sign_update_manifest.py")
    monkeypatch.setenv("STARDIVE_EDITION", "official")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "brain-lock-official.txt").write_bytes(b"official")
    (scripts / "brain-lock-windows.txt").write_bytes(b"windows")
    fixture = tmp_path / "input.txt"
    fixture.write_bytes(b"synthetic metadata input")
    explicit = {"macos-arm64": "a" * 64}
    manifest = builder.build_hotfix_manifest(
        version="1.2.3.1", min_shell_version="1.2.3", brain_archive=fixture, root=tmp_path, deps_sha256=explicit
    )
    assert manifest["deps_sha256"] == {"macos-arm64": "a" * 64}


def test_end_to_end_hotfix_check_apply_fallback_and_health_rollback(tmp_path, monkeypatch):
    signer = _load_module("sign_update_manifest", "scripts/sign_update_manifest.py")
    key_path, keys_file = _make_keypair(tmp_path)
    out_dir = tmp_path / "dist-hotfix"
    out_dir.mkdir()

    archive_path = out_dir / "stardive-brain-0.0.12.1.tar.gz"
    hotfix.build_brain_archive(ROOT, archive_path, "0.0.12.1")
    mac_sha = hashlib.sha256((ROOT / "scripts/brain-lock.txt").read_bytes()).hexdigest()
    win_sha = hashlib.sha256((ROOT / "scripts/brain-lock-windows.txt").read_bytes()).hexdigest()

    manifest = signer.build_hotfix_manifest(
        version="0.0.12.1",
        min_shell_version="0.0.12",
        brain_archive=archive_path,
        deps_sha256={"macos-arm64": mac_sha, "windows-x64": win_sha},
    )
    signer.sign_hotfix_manifest(manifest, key_path, out_dir, keys_file=keys_file)
    signer.verify_hotfix_dir(out_dir, keys_file=keys_file)

    # Also prove the exact CLI subcommands used in release.yml work end to end.
    cli_dir = tmp_path / "dist-cli"
    cli_dir.mkdir()
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/sign_update_manifest.py"),
            "pack-brain",
            "--version",
            "0.0.12.1",
            "--out-dir",
            str(cli_dir),
        ],
        check=True,
    )
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/sign_update_manifest.py"),
            "sign-hotfix",
            "--version",
            "0.0.12.1",
            "--min-shell-version",
            "0.0.12",
            "--brain-archive",
            str(cli_dir / "stardive-brain-0.0.12.1.tar.gz"),
            "--key",
            str(key_path),
            "--keys-file",
            str(keys_file),
            "--out-dir",
            str(cli_dir),
        ],
        check=True,
    )
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/sign_update_manifest.py"),
            "verify-hotfix",
            "--dir",
            str(cli_dir),
            "--keys-file",
            str(keys_file),
        ],
        check=True,
    )

    # Also build a full installer manifest for 0.0.13 so we can test fallback when deps change.
    dmg_fake = tmp_path / "StarDive-macOS.dmg"
    dmg_fake.write_bytes(b"fake-dmg-bytes")
    full_dir = tmp_path / "dist-full"
    full_dir.mkdir()
    full_manifest = signer.build_manifest(version="0.0.13", macos_dmg=dmg_fake, team_id="2AR7MGAGB6")
    signer.sign_manifest(full_manifest, key_path, full_dir, keys_file=keys_file)

    files = {
        "stardive/stardive-hotfix.json": (out_dir / "stardive-hotfix.json").read_bytes(),
        "stardive/stardive-hotfix.json.sig": (out_dir / "stardive-hotfix.json.sig").read_bytes(),
        "stardive/v0.0.12.1/stardive-brain-0.0.12.1.tar.gz": archive_path.read_bytes(),
        "stardive/stardive-update.json": (full_dir / "stardive-update.json").read_bytes(),
        "stardive/stardive-update.json.sig": (full_dir / "stardive-update.json.sig").read_bytes(),
        "stardive/v0.0.13/StarDive-macOS.dmg": dmg_fake.read_bytes(),
    }

    with _StaticMirror(files) as srv:
        feed = update.Feed.loopback_direct(f"http://127.0.0.1:{srv.port}/stardive", keys_file=keys_file)
        patch_root = tmp_path / "patches"

        # 1. Eligible hotfix is returned by hotfix.check_hotfix.
        chk = hotfix.check_hotfix(
            "0.0.12", shell_version="0.0.12", deps_sha256=mac_sha, platform="macos-arm64", feed=feed
        )
        assert chk["status"] == "available" and chk["kind"] == "brain_patch" and chk["version"] == "0.0.12.1"

        # 2. Combined picker routes to full installer 0.0.13 when full installer is strictly newer than hotfix 0.0.12.1.
        comb_newer_full = update._pick_combined_update(
            "0.0.12", "macos-arm64", shell_version="0.0.12", deps_sha256=mac_sha, patch_root=patch_root, feed=feed
        )
        assert comb_newer_full["status"] == "available" and comb_newer_full["kind"] == "installer"
        assert comb_newer_full["version"] == "0.0.13"

        # 3. When full installer is still 0.0.12, combined picker selects the ~1 MB hotfix 0.0.12.1.
        same_full = signer.build_manifest(version="0.0.12", macos_dmg=dmg_fake, team_id="2AR7MGAGB6")
        same_dir = tmp_path / "dist-same"
        same_dir.mkdir()
        signer.sign_manifest(same_full, key_path, same_dir, keys_file=keys_file)
        srv.files["stardive/stardive-update.json"] = (same_dir / "stardive-update.json").read_bytes()
        srv.files["stardive/stardive-update.json.sig"] = (same_dir / "stardive-update.json.sig").read_bytes()

        comb_hotfix = update._pick_combined_update(
            "0.0.12", "macos-arm64", shell_version="0.0.12", deps_sha256=mac_sha, patch_root=patch_root, feed=feed
        )
        assert comb_hotfix["status"] == "available" and comb_hotfix["kind"] == "brain_patch"
        assert comb_hotfix["version"] == "0.0.12.1"

        # 4. Apply hotfix and verify active.json + runtime_status.
        applied = hotfix.download_and_apply(
            "0.0.12",
            shell_version="0.0.12",
            deps_sha256=mac_sha,
            patch_root=patch_root,
            platform="macos-arm64",
            feed=feed,
        )
        assert applied["status"] == "applied" and applied["version"] == "0.0.12.1"
        assert (Path(applied["patch_dir"]) / "freefall" / "__init__.py").is_file()

        brain_dir = tmp_path / "brain"
        brain_dir.mkdir()
        (brain_dir / "manifest.json").write_text(
            json.dumps({"freefall": {"version": "0.0.12"}, "deps_sha256": mac_sha}),
            encoding="utf-8",
        )
        st = hotfix.runtime_status(patch_root=patch_root, brain_dir=brain_dir)
        assert st["patch_version"] == "0.0.12.1" and st["effective_version"] == "0.0.12.1"
        boot_mod = _load_module("brain_boot_e2e", "scripts/brain_boot.py")
        monkeypatch.setattr(boot_mod, "_platform_prefix", lambda: "macos-")
        overlay_path, active_meta = boot_mod.select_overlay(patch_root, "0.0.12", mac_sha, keys_file=keys_file)
        assert overlay_path is not None and active_meta is not None
        assert active_meta["patch_version"] == "0.0.12.1"

        # 5. Two startup failures roll back cleanly to bundled version.
        assert hotfix.record_health(patch_root=patch_root, ok=False)["status"] == "watching"
        rb = hotfix.record_health(patch_root=patch_root, ok=False)
        assert rb["status"] == "rolled_back" and rb["to_version"] == "0.0.12"
        st_after = hotfix.runtime_status(patch_root=patch_root, brain_dir=brain_dir)
        assert st_after["patch_version"] is None and st_after["effective_version"] == "0.0.12"

        # 6. Tampered hotfix signature fails closed (non-recoverable UpdateError).
        srv.files["stardive/stardive-hotfix.json.sig"] = b"0" * 64
        with pytest.raises(update.UpdateError) as exc_info:
            hotfix.check_hotfix(
                "0.0.12", shell_version="0.0.12", deps_sha256=mac_sha, platform="macos-arm64", feed=feed
            )
        assert not exc_info.value.recoverable


def _install_signed_test_overlay(
    tmp_path: Path,
    brain_dir: Path,
    patch_root: Path,
    *,
    bundled_ver: str,
    patch_ver: str,
    deps_sha: str,
    files: dict[str, str],
) -> tuple[Path, Path]:
    """Create an Ed25519-signed test hotfix overlay under ``patch_root`` and install its public key in ``brain_dir``."""
    signer = _load_module("sign_update_manifest", "scripts/sign_update_manifest.py")
    keys_dir = tmp_path / f"keys-{patch_ver}"
    keys_dir.mkdir(parents=True, exist_ok=True)
    key_path, keys_file = _make_keypair(keys_dir)
    (brain_dir / "update_keys.json").write_bytes(keys_file.read_bytes())

    verified_dir = patch_root / "verified" / patch_ver
    verified_dir.mkdir(parents=True, exist_ok=True)
    archive_name = f"stardive-brain-{patch_ver}.tar.gz"
    archive_path = verified_dir / archive_name
    with tarfile.open(archive_path, "w:gz") as tf:
        for arcname, content in sorted(files.items()):
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(name=arcname)
            info.size = len(raw)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(raw))

    manifest = signer.build_hotfix_manifest(
        version=patch_ver,
        min_shell_version=bundled_ver,
        brain_archive=archive_path,
        deps_sha256={
            "macos-arm64": deps_sha,
            "windows-x64": deps_sha,
            "linux-x86_64": deps_sha,
        },
    )
    signer.sign_hotfix_manifest(manifest, key_path, verified_dir, keys_file=keys_file)

    overlay_root = patch_root / "versions" / patch_ver
    if overlay_root.exists():
        import shutil

        shutil.rmtree(overlay_root)
    hotfix.extract_brain_archive(archive_path, overlay_root)

    active = {
        "schema": 1,
        "patch_version": patch_ver,
        "base_version": bundled_ver,
        "deps_sha256": deps_sha,
        "path": f"versions/{patch_ver}",
        "verified": f"verified/{patch_ver}",
        "archive": archive_name,
        "sha256": manifest["asset"]["sha256"],
        "failures": 0,
        "healthy": False,
    }
    (patch_root / "active.json").write_text(json.dumps(active), encoding="utf-8")
    return overlay_root / "freefall", verified_dir


def test_brain_boot_loads_verified_overlay_and_falls_back_on_broken_patch(tmp_path):
    bundled_ver = subprocess.check_output(
        [sys.executable, "-I", "-B", "-c", "import freefall; print(freefall.__version__)"],
        text=True,
    ).strip()

    patch_ver = f"{bundled_ver}.1"
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    boot = brain_dir / "boot.py"
    boot.write_text((ROOT / "scripts" / "brain_boot.py").read_text(encoding="utf-8"), encoding="utf-8")
    deps_sha = "1" * 64
    (brain_dir / "manifest.json").write_text(
        json.dumps({"freefall": {"version": bundled_ver}, "deps_sha256": deps_sha}),
        encoding="utf-8",
    )

    probe = tmp_path / "probe.py"
    probe.write_text(
        "import os\nimport freefall\nprint(freefall.__version__, os.environ.get('STARDIVE_PATCH_VERSION', ''))\n",
        encoding="utf-8",
    )

    patch_root = tmp_path / "patches"
    overlay, verified_dir = _install_signed_test_overlay(
        tmp_path,
        brain_dir,
        patch_root,
        bundled_ver=bundled_ver,
        patch_ver=patch_ver,
        deps_sha=deps_sha,
        files={"freefall/__init__.py": f'__version__ = "{patch_ver}"\n'},
    )

    def run_boot(*extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-I", "-B", str(boot), "--patch-root", str(patch_root), *extra, str(probe)],
            capture_output=True,
            text=True,
            check=True,
        )

    # Valid signed overlay overrides freefall.__version__.
    ok = run_boot()
    assert ok.stdout.strip() == f"{patch_ver} {patch_ver}"

    # --no-patch skips overlay.
    no_patch = run_boot("--no-patch")
    assert no_patch.stdout.strip() == bundled_ver

    # Native binary inside overlay causes boot.py to refuse the overlay.
    evil_bin = overlay / "native.dylib"
    evil_bin.write_bytes(b"binary")
    refused = run_boot()
    assert refused.stdout.strip() == bundled_ver
    evil_bin.unlink()

    # Tampering an extracted .py file (1 byte changed) causes boot.py to refuse the overlay.
    orig_init = (overlay / "__init__.py").read_bytes()
    (overlay / "__init__.py").write_bytes(orig_init + b"# tampered\n")
    assert run_boot().stdout.strip() == bundled_ver
    (overlay / "__init__.py").write_bytes(orig_init)
    assert run_boot().stdout.strip() == f"{patch_ver} {patch_ver}"

    # Planting an extra .py file outside the signed archive causes boot.py to refuse the overlay.
    extra_py = overlay / "injected.py"
    extra_py.write_text("x = 1\n", encoding="utf-8")
    assert run_boot().stdout.strip() == bundled_ver
    extra_py.unlink()

    # Missing or forged signature causes boot.py to refuse the overlay.
    sig_file = verified_dir / "stardive-hotfix.json.sig"
    orig_sig = sig_file.read_bytes()
    sig_file.write_bytes(base64.b64encode(b"\x00" * 64))
    assert run_boot().stdout.strip() == bundled_ver
    sig_file.unlink()
    assert run_boot().stdout.strip() == bundled_ver
    sig_file.write_bytes(orig_sig)
    assert run_boot().stdout.strip() == f"{patch_ver} {patch_ver}"

    # Signed broken overlay raising ImportError falls back immediately in the same run and increments failures.
    _install_signed_test_overlay(
        tmp_path / "broken",
        brain_dir,
        patch_root,
        bundled_ver=bundled_ver,
        patch_ver=patch_ver,
        deps_sha=deps_sha,
        files={"freefall/__init__.py": "import nonexistent_broken_module_xyz\n"},
    )
    fallback = run_boot()
    assert fallback.stdout.strip() == bundled_ver
    assert "falling back to bundled brain" in fallback.stderr
    recorded = json.loads((patch_root / "active.json").read_text(encoding="utf-8"))
    assert recorded["failures"] == 1


def test_brain_boot_dispatches_stardive_console_entry_with_hotfix(tmp_path):
    from freefall import __version__ as bundled_ver

    patch_ver = f"{bundled_ver}.1"
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    boot = brain_dir / "boot.py"
    boot.write_text((ROOT / "scripts" / "brain_boot.py").read_text(encoding="utf-8"), encoding="utf-8")
    deps_sha = "2" * 64
    (brain_dir / "manifest.json").write_text(
        json.dumps({"freefall": {"version": bundled_ver}, "deps_sha256": deps_sha}),
        encoding="utf-8",
    )

    patch_root = tmp_path / "patches"
    _install_signed_test_overlay(
        tmp_path,
        brain_dir,
        patch_root,
        bundled_ver=bundled_ver,
        patch_ver=patch_ver,
        deps_sha=deps_sha,
        files={
            "freefall/__init__.py": f'__version__ = "{patch_ver}"\n',
            "freefall/cli.py": (
                "import os, sys\n"
                "def main(argv=None):\n"
                "    print('stardive-entry', sys.argv[0], *sys.argv[1:], os.environ.get('STARDIVE_PATCH_VERSION', ''))\n"
                "    return 0\n"
            ),
        },
    )

    out = subprocess.run(
        [sys.executable, "-I", "-B", str(boot), "--patch-root", str(patch_root), "stardive", "serve", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == f"stardive-entry stardive serve --help {patch_ver}"


def test_upload_oss_hotfix_publishes_archive_before_manifest_and_verifies_public(tmp_path, monkeypatch):
    from benchmark_approval_fixture import allow_fixture

    signer = _load_module("sign_update_manifest", "scripts/sign_update_manifest.py")
    upload_oss = _load_module("upload_oss", "scripts/upload_oss.py")
    key_path, keys_file = _make_keypair(tmp_path)
    out_dir = tmp_path / "dist-hotfix"
    out_dir.mkdir()
    archive_path = out_dir / "stardive-brain-0.0.12.1.tar.gz"
    hotfix.build_brain_archive(ROOT, archive_path, "0.0.12.1")
    manifest = signer.build_hotfix_manifest(
        version="0.0.12.1",
        min_shell_version="0.0.12",
        brain_archive=archive_path,
        deps_sha256={"macos-arm64": "a" * 64, "windows-x64": "b" * 64},
    )
    signer.sign_hotfix_manifest(manifest, key_path, out_dir, keys_file=keys_file)

    allow_fixture(monkeypatch, out_dir, "0.0.12.1", [archive_path.name])
    tag, plan = upload_oss.hotfix_upload_plan(out_dir, "stardive")
    assert tag == "v0.0.12.1"
    keys = [key for _, key, _, _ in plan]
    assert keys == [
        "stardive/v0.0.12.1/stardive-brain-0.0.12.1.tar.gz",
        "stardive/stardive-brain-0.0.12.1.tar.gz",
        "stardive/v0.0.12.1/stardive-hotfix.json.sig",
        "stardive/v0.0.12.1/stardive-hotfix.json",
        "stardive/stardive-hotfix.json.sig",
        "stardive/stardive-hotfix.json",
    ]

    with _StaticMirror({}) as srv:
        res = upload_oss.publish_hotfix_dir(
            out_dir,
            bucket="starixs-downloads",
            prefix="stardive",
            access_key_id="AK_TEST",
            access_key_secret="SK_TEST",
            keys_file=keys_file,
            host_override="127.0.0.1",
            scheme="http",
            port=srv.port,
            public_read=True,
            verify_public=True,
        )
        assert res["ok"] is True and res["version"] == "0.0.12.1"
        assert any(u.endswith("/stardive/stardive-hotfix.json") for u in res["verified_urls"])


@pytest.mark.parametrize("patched", [False, True])
def test_windows_voice_models_stay_in_the_installer_after_a_hotfix(monkeypatch, tmp_path, patched):
    from freefall.audio import speaker_embedding as se

    fake_prefix = tmp_path / "brain" / "python"
    fake_prefix.mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(fake_prefix))
    if patched:
        monkeypatch.setenv("STARDIVE_PATCH_VERSION", "1.2.3.1")
    else:
        monkeypatch.delenv("STARDIVE_PATCH_VERSION", raising=False)

    # Bundled FireRedVAD lives at brain/models/firered-vad beside python/, unaffected by boot.py hotfixes.
    dirs = se.bundled_vad_dirs()
    assert dirs[0] == tmp_path / "brain" / "models" / se.BUNDLED_FIRERED_DIR
    if patched:
        dirs[0].mkdir(parents=True)
        (dirs[0] / se.FIRERED).write_bytes(b"corrupt model")
        with pytest.raises(se.SpeakerModelUnavailableError, match="SHA-256"):
            se.checked_file(dirs[0], se.FIRERED)


def test_windows_speaker_embedding_model_mirror_urls(monkeypatch):
    from freefall.audio import speaker_embedding as se

    monkeypatch.delenv("FREEFALL_VOICE_MODEL_BASE", raising=False)
    speaker_urls = se.model_urls(se.SPEAKER)
    assert speaker_urls[0].startswith("https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/models/")
    assert speaker_urls[-1] == se.MODELS[se.SPEAKER][1]

    monkeypatch.setenv("FREEFALL_VOICE_MODEL_BASE", "https://mirror.example.com/voice")
    firered_urls = se.model_urls(se.FIRERED)
    assert firered_urls[0] == f"https://mirror.example.com/voice/{se.FIRERED}"
    assert any("hf-mirror.com" in u for u in firered_urls)
    assert firered_urls[-1] == se.MODELS[se.FIRERED][1]


def test_packaging_parity_and_windows_desktop_hardening():
    gate = _load_module("ci_gate", "scripts/ci/gate.py")
    assert gate.package_data() == []

    bump = _load_module("bump_version", "scripts/bump_version.py")
    assert bump.main(["--check"]) == 0

    win_build = (ROOT / "clients/windows-app/build.ps1").read_text(encoding="utf-8")
    assert "[ValidateSet('release', 'debug')][string]$Profile = 'release'" in win_build
    assert "+crt-static" in win_build
    assert "check_msi.py') imports" in win_build
    assert "brain/boot.py" in win_build
    assert "@{ HostPython = $HostPython; Version = $Version; SkipMsi = $true }" in win_build
    assert "@('-HostPython'" not in win_build

    wf = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "build.ps1 -Output clients/windows-app/out -Profile release" in wf
    assert "sign_update_manifest.py pack-brain" in wf
    assert "sign_update_manifest.py sign-hotfix" in wf
    assert "sign_update_manifest.py verify-hotfix" in wf
    assert "cryptography==47.0.1" not in wf
    assert "--only-binary=:all: --require-hashes --no-deps -r scripts/ci/requirements-signer.txt" in wf
    assert "CRYPTO_PIN=" not in wf

    pkg_ps1 = (ROOT / "windows-ui/package.ps1").read_text(encoding="utf-8")
    assert "SILERO-LICENSE" in pkg_ps1
    assert "brain\\\\boot\\.py" in pkg_ps1
    assert "brain\\\\manifest\\.json" in pkg_ps1

    rel_files = _load_module("release_files_check", "scripts/ci/release_files.py")
    assert rel_files.is_allowed("StarDive-windows-x64.exe")
    assert rel_files.is_allowed("stardive-brain-0.0.12.1.tar.gz")
    assert rel_files.is_allowed("stardive-hotfix.json")
    assert rel_files.is_allowed("stardive-hotfix.json.sig")
    assert not rel_files.is_allowed("stardive-brain-../evil.tar.gz")


def test_hotfix_fallback_never_resurrects_broken_patch_and_rolls_back_on_second_failure(tmp_path):
    # Query the isolated (-I) interpreter's bundled version so this test passes even in a shared-venv git worktree.
    bundled_ver = subprocess.check_output(
        [sys.executable, "-I", "-B", "-c", "import freefall; print(freefall.__version__)"],
        text=True,
    ).strip()

    patch_ver = f"{bundled_ver}.1"
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    boot = brain_dir / "boot.py"
    boot.write_text((ROOT / "scripts" / "brain_boot.py").read_text(encoding="utf-8"), encoding="utf-8")
    deps_sha = "3" * 64
    (brain_dir / "manifest.json").write_text(
        json.dumps({"freefall": {"version": bundled_ver}, "deps_sha256": deps_sha}),
        encoding="utf-8",
    )

    probe = tmp_path / "probe.py"
    probe.write_text(
        "import json, os\nimport freefall\n"
        "print(json.dumps({'ver': freefall.__version__, 'patch': os.environ.get('STARDIVE_PATCH_VERSION'), "
        "'fallback': os.environ.get('STARDIVE_PATCH_FALLBACK')}))\n",
        encoding="utf-8",
    )

    patch_root = tmp_path / "patches"
    _install_signed_test_overlay(
        tmp_path,
        brain_dir,
        patch_root,
        bundled_ver=bundled_ver,
        patch_ver=patch_ver,
        deps_sha=deps_sha,
        files={"freefall/__init__.py": "import nonexistent_broken_module_abc123\n"},
    )

    def run_boot() -> dict:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(boot), "--patch-root", str(patch_root), str(probe)],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout.strip())

    # 1st launch: broken overlay falls back to bundled brain, sets STARDIVE_PATCH_FALLBACK,
    # clears STARDIVE_PATCH_VERSION, writes runtime.json(fallback=True), increments failures=1.
    out1 = run_boot()
    assert out1 == {"ver": bundled_ver, "patch": None, "fallback": patch_ver}
    rt1 = json.loads((patch_root / "runtime.json").read_text(encoding="utf-8"))
    assert rt1["fallback"] is True and rt1["patch_version"] is None and rt1["fallback_from"] == patch_ver

    # Reporting ok=True while running fallback MUST NOT mark broken patch healthy or clear failures.
    res_fb = hotfix.record_health(patch_root=patch_root, ok=True)
    assert res_fb["status"] == "fallback" and res_fb["failures"] == 1
    active1 = json.loads((patch_root / "active.json").read_text(encoding="utf-8"))
    assert active1["healthy"] is False and active1["failures"] == 1

    # Explicit mismatched or empty --patch-version also refuses confirmation.
    assert hotfix.record_health(patch_root=patch_root, ok=True, patch_version="")["status"] == "mismatch"
    assert hotfix.record_health(patch_root=patch_root, ok=True, patch_version="9.9.9.9")["status"] == "mismatch"

    # 2nd launch: hits MAX_FAILURES (2) -> boot.py removes active.json immediately and records rolled_back.
    out2 = run_boot()
    assert out2 == {"ver": bundled_ver, "patch": None, "fallback": patch_ver}
    assert not (patch_root / "active.json").exists()
    rt2 = json.loads((patch_root / "runtime.json").read_text(encoding="utf-8"))
    assert rt2["rolled_back"] is True and rt2["to_version"] == bundled_ver

    # Next ok=True health check surfaces the rollback notice once and clears runtime.json.
    rb = hotfix.record_health(patch_root=patch_root, ok=True)
    assert rb == {"status": "rolled_back", "from_version": patch_ver, "to_version": bundled_ver}
    assert not (patch_root / "runtime.json").exists()
    assert hotfix.record_health(patch_root=patch_root, ok=True) == {"status": "none"}


def test_record_health_refuses_to_resurrect_patch_already_at_failure_limit_and_cli_patch_version(tmp_path, capsys):
    from freefall.cli import main as cli_main

    patch_root = tmp_path / "patches"
    patch_root.mkdir()
    active_file = patch_root / "active.json"
    active_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "patch_version": "0.0.26.1",
                "base_version": "0.0.26",
                "deps_sha256": "a" * 64,
                "path": "versions/0.0.26.1",
                "failures": hotfix.MAX_PATCH_FAILURES,
                "healthy": False,
            }
        ),
        encoding="utf-8",
    )
    rb = hotfix.record_health(patch_root=patch_root, ok=True, patch_version="0.0.26.1")
    assert rb == {"status": "rolled_back", "from_version": "0.0.26.1", "to_version": "0.0.26"}
    assert not active_file.exists()

    # CLI hotfix-health accepts optional --patch-version.
    active_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "patch_version": "0.0.26.2",
                "base_version": "0.0.26",
                "deps_sha256": "a" * 64,
                "path": "versions/0.0.26.2",
                "failures": 0,
                "healthy": False,
            }
        ),
        encoding="utf-8",
    )
    assert (
        cli_main(
            [
                "update",
                "hotfix-health",
                "--json",
                "--ok",
                "--patch-root",
                str(patch_root),
                "--patch-version",
                "0.0.26.1",
            ]
        )
        == 0
    )
    mismatch = json.loads(capsys.readouterr().out)
    assert mismatch["status"] == "mismatch"

    assert (
        cli_main(
            [
                "update",
                "hotfix-health",
                "--json",
                "--ok",
                "--patch-root",
                str(patch_root),
                "--patch-version",
                "0.0.26.2",
            ]
        )
        == 0
    )
    confirmed = json.loads(capsys.readouterr().out)
    assert confirmed == {"status": "confirmed", "version": "0.0.26.2"}


def test_bump_version_monotonic_bundle_build_number_and_full_check(tmp_path):
    bump = _load_module("bump_version_monotonic", "scripts/bump_version.py")
    assert bump.bundle_build_number("0.0.26") == "26"
    assert bump.bundle_build_number("0.1.0") == "100"
    assert bump.bundle_build_number("1.2.3") == "10203"
    assert int(bump.bundle_build_number("0.1.0")) > int(bump.bundle_build_number("0.0.99"))

    # Copy all version-tracked files into a temporary repo, bump to 0.1.0, and verify check_versions catches drift.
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

    assert bump.check_versions(tmp_path) == []
    bump.bump("0.1.0", root=tmp_path)
    assert bump.check_versions(tmp_path) == []

    import plistlib

    plist = plistlib.loads((tmp_path / "app/Resources/StarDive-Info.plist").read_bytes())
    assert plist["CFBundleShortVersionString"] == "0.1.0"
    assert plist["CFBundleVersion"] == "100"
    assert "Release-v0.1.0" in (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "Release-v0.1.0" in (tmp_path / "README.zh-CN.md").read_text(encoding="utf-8")

    # Drift in any tracked file (e.g. __init__.py or README badge) must be caught by check_versions.
    init_file = tmp_path / "src/freefall/__init__.py"
    init_file.write_text('__version__ = "0.0.1"\n', encoding="utf-8")
    assert "src/freefall/__init__.py" in bump.check_versions(tmp_path)

    readme = tmp_path / "README.md"
    readme.write_text(readme.read_text(encoding="utf-8").replace("Release-v0.1.0", "Release-v0.0.22"), encoding="utf-8")
    assert "README.md" in bump.check_versions(tmp_path)


def test_windows_desktop_update_ignores_root_brain_hotfix_channel(tmp_path, monkeypatch):
    # Even when a higher mainline hotfix exists in the root channel or a stale
    # patch_version is cached locally, Windows desktop must only check the
    # dedicated stardive/windows EXE channel using its own shell version.
    patch_root = tmp_path / "patches"
    overlay = patch_root / "versions" / "0.0.35.1" / "freefall"
    overlay.mkdir(parents=True)
    (overlay / "__init__.py").write_text('__version__ = "0.0.35.1"\n', encoding="utf-8")
    (patch_root / "active.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "patch_version": "0.0.35.1",
                "base_version": "0.0.30",
                "deps_sha256": "a" * 64,
                "path": "versions/0.0.35.1",
                "failures": 0,
                "healthy": True,
            }
        ),
        encoding="utf-8",
    )

    asset = {"name": "StarDive-windows-x64.exe", "publisher": "Beijing Starixs Technology Co., Ltd"}
    checked_calls: list[tuple[str, str, str]] = []

    def fake_check(current_ver, plat, *, feed=None, **_):
        checked_calls.append((current_ver, plat, feed.api_base if feed else ""))
        return {"status": "available", "version": "0.0.31", "asset": asset}

    def fail_if_hotfix_checked(*_, **__):
        raise AssertionError("windows_desktop update check must not query root brain hotfix channel")

    monkeypatch.setattr(update, "check", fake_check)
    monkeypatch.setattr(hotfix, "check_hotfix", fail_if_hotfix_checked)
    monkeypatch.setattr(
        hotfix,
        "read_bundled_runtime",
        lambda _brain_dir=None: {"version": "0.0.30", "deps_sha256": "a" * 64},
    )

    out = update._pick_combined_update(
        "0.0.35.1",
        "windows-x64",
        shell_version="0.0.30",
        deps_sha256="a" * 64,
        patch_root=patch_root,
        windows_desktop=True,
    )
    assert out["status"] == "available"
    assert out["kind"] == "installer"
    assert out["version"] == "0.0.31"
    assert out["current"] == "0.0.30"
    assert checked_calls == [("0.0.30", "windows-x64", update.OFFICIAL_OSS_BASE + "/windows")]


def test_packaging_ci_nsis_and_script_hardening_guards():
    # [X-3] + [X-6]: NSIS cleans both Run values, removes empty/discarded rollback dir,
    # waits for updater PID, probes locked binaries before rollback, writes manifest.txt, replaces brain/ cleanly.
    nsi = (ROOT / "windows-ui/Setup.nsi").read_text(encoding="utf-8")
    assert 'ReadRegStr $1 HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Run" "StarDiveIslandTest007"' in nsi
    assert 'DeleteRegValue HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Run" "StarDiveIslandTest007"' in nsi
    assert 'ReadRegStr $1 HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Run" "${APP_DIR}"' in nsi
    assert 'File "/oname=$INSTDIR\\.stardive-rollback\\manifest.txt" "${MANIFESTS}\\rollback-manifest.txt"' in nsi
    assert 'RMDir "$INSTDIR\\.stardive-rollback"' in nsi
    assert "manifest.txt" in nsi
    assert "/WAITPID=" in nsi
    assert "CreateFileW" in nsi
    assert "ProbeFileUnlocked" in nsi
    assert ".discarded" in nsi

    pkg = (ROOT / "windows-ui/package.ps1").read_text(encoding="utf-8")
    assert "rollback-manifest.txt" in pkg
    assert "brain-prev" in pkg
    assert "/REBOOTOK" in pkg

    # Windows docs match dialogue-based confirmation (no legacy clickable confirm bar or hover countdown).
    win_readme = (ROOT / "clients/windows-app/README.md").read_text(encoding="utf-8")
    doubao_doc = (ROOT / "DOUBAO.zh-CN.md").read_text(encoding="utf-8")
    assert "一次性确认条" not in win_readme
    assert "再点「确认」或「取消」" not in win_readme
    assert "查看确认条并选择拒绝" not in doubao_doc
    assert "鼠标悬停可暂停本地倒计时" not in doubao_doc

    # Windows UI retires chatgpt subscription option and backend rejects it explicitly.
    win_html = (ROOT / "clients/windows-app/ui/index.html").read_text(encoding="utf-8")
    assert 'data-provider="chatgpt"' not in win_html
    win_host = (ROOT / "clients/windows-app/src-tauri/src/session_host.rs").read_text(encoding="utf-8")
    assert "Windows 版本暂不支持 ChatGPT 订阅" in win_host

    # Windows port selection rolls forward even when primary port holds an external StarDive listener.
    win_bm = (ROOT / "clients/windows-app/src-tauri/src/brain_manager.rs").read_text(encoding="utf-8")
    assert "PortListener::StarDive | PortListener::Other | PortListener::Reserved" in win_bm

    # [X-4]: Makefile and CI cover brain-lock-windows.txt and windows-app Rust crate.
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "scripts/brain-lock-windows.txt" in makefile
    assert "cargo-deny --config clients/deny.toml --manifest-path clients/windows-app/src-tauri/Cargo.toml" in makefile
    assert "fmt --manifest-path clients/windows-app/src-tauri/Cargo.toml --all --check" in makefile

    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "cargo clippy --locked --manifest-path clients/windows-app/src-tauri/Cargo.toml" in ci
    assert "cargo test --locked --manifest-path clients/windows-app/src-tauri/Cargo.toml" in ci

    # [X-8]: bundle.sh restores keychains on INT/TERM, check_dmg.sh uses mktemp -d, build.ps1 uses sys.argv[1].
    bundle = (ROOT / "app/scripts/bundle.sh").read_text(encoding="utf-8")
    assert "trap 'restore_keychains' EXIT" in bundle
    assert "INT" in bundle and "TERM" in bundle

    check_dmg = (ROOT / "scripts/check_dmg.sh").read_text(encoding="utf-8")
    assert 'mktemp -d "$MNT_BASE/mnt.XXXXXX"' in check_dmg
    assert 'rmdir "$MNT"' in check_dmg

    win_build = (ROOT / "clients/windows-app/build.ps1").read_text(encoding="utf-8")
    assert "pathlib.Path(sys.argv[1])" in win_build
    assert "r'$repo/pyproject.toml'" not in win_build
