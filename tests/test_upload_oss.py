"""Offline tests for scripts/upload_oss.py and the release.yml publish-oss job."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import importlib.util
import json
import socketserver
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_keypair(tmp_path: Path) -> tuple[Path, Path]:
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    priv_path = tmp_path / "release-ed25519.pk8.pem"
    priv_path.write_bytes(priv_pem)
    priv_path.chmod(0o600)
    keys_file = tmp_path / "update_keys.json"
    keys_file.write_text(
        json.dumps({"schema": 1, "keys": [{"id": "test-2026", "ed25519": base64.b64encode(pub_raw).decode("ascii")}]})
        + "\n",
        encoding="utf-8",
    )
    return priv_path, keys_file


class _MockOSS:
    def __init__(self):
        self.received: list[dict] = []
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}

        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_PUT(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                outer.received.append({"path": self.path, "headers": hdrs, "body": body})
                outer.objects[self.path] = (body, hdrs)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                item = outer.objects.get(self.path)
                if item is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body, hdrs = item
                if hdrs.get("x-oss-object-acl") != "public-read":
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                rng = self.headers.get("Range")
                if rng == "bytes=0-0" and body:
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes 0-0/{len(body)}")
                    self.send_header("Content-Length", "1")
                    self.end_headers()
                    self.wfile.write(body[:1])
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        self._srv = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._srv.shutdown()
        self._srv.server_close()


def test_oss_v1_signature_matches_spec():
    upload_oss = _load_module("upload_oss_sig", "scripts/upload_oss.py")
    auth = upload_oss.sign_v1(
        method="PUT",
        content_md5="1B2M2Y8AsgTpgAmY7PhCfg==",
        content_type="application/x-apple-diskimage",
        date_gmt="Sun, 20 Dec 2026 09:50:00 GMT",
        bucket="starixs-downloads",
        key="stardive/v0.0.2/StarDive-macOS.dmg",
        access_key_id="LTAI_TEST_ID",
        access_key_secret="TEST_SECRET_VALUE",
    )
    expected_str = (
        "PUT\n"
        "1B2M2Y8AsgTpgAmY7PhCfg==\n"
        "application/x-apple-diskimage\n"
        "Sun, 20 Dec 2026 09:50:00 GMT\n"
        "/starixs-downloads/stardive/v0.0.2/StarDive-macOS.dmg"
    )
    expected_sig = base64.b64encode(
        hmac.new(b"TEST_SECRET_VALUE", expected_str.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")
    assert auth == f"OSS LTAI_TEST_ID:{expected_sig}"


def test_publish_dir_verifies_and_uploads_manifest_last(tmp_path, monkeypatch):
    from benchmark_approval_fixture import allow_fixture

    signer = _load_module("sign_for_upload", "scripts/sign_update_manifest.py")
    upload_oss = _load_module("upload_oss_run", "scripts/upload_oss.py")
    priv_path, keys_file = _make_keypair(tmp_path)

    dist = tmp_path / "dist"
    dist.mkdir()
    dmg = dist / "StarDive-macOS.dmg"
    msi = dist / "StarDive-windows-x64.msi"
    dmg.write_bytes(b"dmg-payload-data" * 128)
    msi.write_bytes(b"msi-payload-data" * 64)
    (dist / "SHA256SUMS").write_text(
        f"{hashlib.sha256(dmg.read_bytes()).hexdigest()}  StarDive-macOS.dmg\n"
        f"{hashlib.sha256(msi.read_bytes()).hexdigest()}  StarDive-windows-x64.msi\n",
        encoding="utf-8",
    )
    manifest = signer.build_manifest(version="0.0.2", macos_dmg=dmg, windows_msi=msi, team_id="2AR7MGAGB6")
    signer.sign_manifest(manifest, priv_path, dist, keys_file=keys_file)

    allow_fixture(monkeypatch, dist, "0.0.2", [dmg.name, msi.name])
    with _MockOSS() as srv:
        res = upload_oss.publish_dir(
            dist,
            bucket="starixs-downloads",
            prefix="stardive",
            access_key_id="AK_TEST",
            access_key_secret="SK_TEST",
            keys_file=keys_file,
            host_override="127.0.0.1",
            scheme="http",
            port=srv.port,
        )

    assert res["ok"] is True
    assert res["tag"] == "v0.0.2"
    paths = [req["path"] for req in srv.received]
    assert paths == [
        "/stardive/v0.0.2/StarDive-macOS.dmg",
        "/stardive/StarDive-macOS.dmg",
        "/stardive/v0.0.2/StarDive-windows-x64.msi",
        "/stardive/StarDive-windows-x64.msi",
        "/stardive/SHA256SUMS",
        "/stardive/v0.0.2/stardive-update.json.sig",
        "/stardive/v0.0.2/stardive-update.json",
        "/stardive/stardive-update.json.sig",
        "/stardive/stardive-update.json",
    ]
    # Immutable cache for versioned installers, no-cache for flat/manifest files.
    assert srv.received[0]["headers"]["cache-control"] == "public, max-age=31536000, immutable"
    assert srv.received[1]["headers"]["cache-control"] == "no-cache"
    assert srv.received[-1]["headers"]["cache-control"] == "no-cache, must-revalidate"
    assert srv.received[0]["headers"]["content-type"] == "application/x-apple-diskimage"
    assert srv.received[2]["headers"]["content-type"] == "application/x-msi"
    # Every upload includes Content-MD5 matching the transmitted body.
    for req in srv.received:
        want_md5 = base64.b64encode(hashlib.md5(req["body"]).digest()).decode("ascii")
        assert req["headers"]["content-md5"] == want_md5
        assert req["headers"]["authorization"].startswith("OSS AK_TEST:")
        assert "x-oss-object-acl" not in req["headers"]


def test_public_windows_objects_only(tmp_path, monkeypatch):
    from benchmark_approval_fixture import allow_fixture

    signer = _load_module("sign_windows", "scripts/sign_update_manifest.py")
    uploader = _load_module("upload_windows", "scripts/upload_oss.py")
    priv, keys = _make_keypair(tmp_path)
    exe = tmp_path / "StarDive-windows-x64.exe"
    exe.write_bytes(b"windows-exe")
    manifest = signer.build_manifest(version="0.0.5", windows_msi=exe)
    signer.sign_manifest(manifest, priv, tmp_path, keys_file=keys)
    checksum = tmp_path / "SHA256SUMS"
    checksum.write_text(f"{hashlib.sha256(exe.read_bytes()).hexdigest()}  {exe.name}\n", encoding="ascii")
    allow_fixture(monkeypatch, tmp_path, "0.0.5", [exe.name])
    with _MockOSS() as server:
        kwargs = dict(
            access_key_id="test",
            access_key_secret="fixture",
            keys_file=keys,
            host_override="127.0.0.1",
            port=server.port,
            scheme="http",
            public_windows=True,
        )
        with pytest.raises(SystemExit, match="prefix"):
            uploader.publish_dir(tmp_path, prefix="stardive", **kwargs)
        uploader.publish_dir(tmp_path, prefix="stardive/windows", **kwargs)
        checksum.write_text("wrong", encoding="ascii")
        with pytest.raises(SystemExit, match="checksum"):
            uploader.publish_dir(tmp_path, prefix="stardive/windows", **kwargs)
    assert len(server.received) == 7
    for item in server.received:
        headers = item["headers"]
        assert item["path"].startswith("/stardive/windows/")
        assert headers["x-oss-object-acl"] == "public-read"
        canonical = (
            f"PUT\n{headers['content-md5']}\n{headers['content-type']}\n{headers['date']}\n"
            f"x-oss-object-acl:public-read\n/starixs-downloads{item['path']}"
        )
        signature = hmac.digest(b"fixture", canonical.encode(), "sha1")
        assert headers["authorization"] == "OSS test:" + base64.b64encode(signature).decode()


def test_publish_dir_refuses_tampered_binary(tmp_path):
    signer = _load_module("sign_for_tamper", "scripts/sign_update_manifest.py")
    upload_oss = _load_module("upload_oss_tamper", "scripts/upload_oss.py")
    priv_path, keys_file = _make_keypair(tmp_path)

    dist = tmp_path / "dist"
    dist.mkdir()
    dmg = dist / "StarDive-macOS.dmg"
    dmg.write_bytes(b"original-dmg")
    (dist / "SHA256SUMS").write_text("0" * 64 + "  StarDive-macOS.dmg\n", encoding="utf-8")
    manifest = signer.build_manifest(version="0.0.2", macos_dmg=dmg, team_id="2AR7MGAGB6")
    signer.sign_manifest(manifest, priv_path, dist, keys_file=keys_file)
    # Tamper after signing
    dmg.write_bytes(b"tampered-dmg")

    with pytest.raises(SystemExit, match="SHA-256 mismatch"):
        upload_oss.publish_dir(
            dist,
            access_key_id="AK_TEST",
            access_key_secret="SK_TEST",
            keys_file=keys_file,
            dry_run=True,
        )


def test_public_read_upload_and_post_publish_verification(tmp_path, monkeypatch):
    from benchmark_approval_fixture import allow_fixture

    signer = _load_module("sign_for_public_verify", "scripts/sign_update_manifest.py")
    upload_oss = _load_module("upload_oss_public_verify", "scripts/upload_oss.py")
    priv_path, keys_file = _make_keypair(tmp_path)

    dist = tmp_path / "dist"
    dist.mkdir()
    dmg = dist / "StarDive-macOS.dmg"
    dmg.write_bytes(b"public-dmg-payload" * 64)
    (dist / "SHA256SUMS").write_text(
        f"{hashlib.sha256(dmg.read_bytes()).hexdigest()}  StarDive-macOS.dmg\n",
        encoding="utf-8",
    )
    manifest = signer.build_manifest(version="0.0.13", macos_dmg=dmg, team_id="2AR7MGAGB6")
    signer.sign_manifest(manifest, priv_path, dist, keys_file=keys_file)

    allow_fixture(monkeypatch, dist, "0.0.13", [dmg.name])
    with _MockOSS() as srv:
        # Uploading without public_read fails public verification (HTTP 403).
        with pytest.raises(SystemExit, match="HTTP 403"):
            upload_oss.publish_dir(
                dist,
                bucket="starixs-downloads",
                prefix="stardive",
                access_key_id="AK_TEST",
                access_key_secret="SK_TEST",
                keys_file=keys_file,
                host_override="127.0.0.1",
                scheme="http",
                port=srv.port,
                public_read=False,
                verify_public=True,
            )

        # Uploading with public_read passes signature + Range 206 verification.
        res = upload_oss.publish_dir(
            dist,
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
        assert res["ok"] is True
        assert any(u.endswith("/stardive/v0.0.13/StarDive-macOS.dmg") for u in res["verified_urls"])
        assert any(u.endswith("/stardive/stardive-update.json") for u in res["verified_urls"])
        assert all("windows" not in path and "hotfix" not in path for path in srv.objects)


def test_release_workflow_has_guarded_publish_oss_job():
    wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in wf
    assert "allow_non_tag_oss:" in wf
    assert "publish-oss:" in wf
    assert "needs: [version, dmg, msi, benchmark-acceptance]" in wf
    assert "scripts/upload_oss.py --dir dist --public-read --verify-public" in wf
    assert "refusing to publish an unnotarized macOS DMG" in wf
    # Both hotfix and publish-oss require a v* tag or explicit allow_non_tag_oss opt-in.
    assert wf.count("startsWith(github.ref, 'refs/tags/v')") >= 2
    assert wf.count("inputs.allow_non_tag_oss == true") >= 2


def test_macos_only_publish_preserves_other_platform_channels_and_client_fallback(tmp_path, monkeypatch):
    from benchmark_approval_fixture import allow_fixture
    from freefall import update

    signer = _load_module("sign_for_channel_preserve", "scripts/sign_update_manifest.py")
    upload_oss = _load_module("upload_oss_channel_preserve", "scripts/upload_oss.py")
    priv_path, keys_file = _make_keypair(tmp_path)

    # 1. Full multi-platform release v0.0.14 (macOS + Windows MSI).
    dist14 = tmp_path / "dist14"
    dist14.mkdir()
    dmg14 = dist14 / "StarDive-macOS.dmg"
    msi14 = dist14 / "StarDive-windows-x64.msi"
    dmg14.write_bytes(b"dmg-0.0.14-payload" * 32)
    msi14.write_bytes(b"msi-0.0.14-payload" * 32)
    (dist14 / "SHA256SUMS").write_text(
        f"{hashlib.sha256(dmg14.read_bytes()).hexdigest()}  StarDive-macOS.dmg\n"
        f"{hashlib.sha256(msi14.read_bytes()).hexdigest()}  StarDive-windows-x64.msi\n",
        encoding="utf-8",
    )
    m14 = signer.build_manifest(version="0.0.14", macos_dmg=dmg14, windows_msi=msi14, team_id="2AR7MGAGB6")
    signer.sign_manifest(m14, priv_path, dist14, keys_file=keys_file)

    # 2. Subsequent macOS-only release v0.0.26.
    dist26 = tmp_path / "dist26"
    dist26.mkdir()
    dmg26 = dist26 / "StarDive-macOS.dmg"
    dmg26.write_bytes(b"dmg-0.0.26-payload" * 32)
    (dist26 / "SHA256SUMS").write_text(
        f"{hashlib.sha256(dmg26.read_bytes()).hexdigest()}  StarDive-macOS.dmg\n",
        encoding="utf-8",
    )
    m26 = signer.build_manifest(version="0.0.26", macos_dmg=dmg26, team_id="2AR7MGAGB6")
    signer.sign_manifest(m26, priv_path, dist26, keys_file=keys_file)

    allow_fixture(monkeypatch, dist14, "0.0.14", [dmg14.name, msi14.name])
    with _MockOSS() as srv:
        upload_oss.publish_dir(
            dist14,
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

        allow_fixture(monkeypatch, dist26, "0.0.26", [dmg26.name])
        # Without preserve_channels and without allow_platform_drop, dropping windows-x64 is refused.
        with pytest.raises(SystemExit, match="drop platform\\(s\\) windows-x64"):
            upload_oss.publish_dir(
                dist26,
                bucket="starixs-downloads",
                prefix="stardive",
                access_key_id="AK_TEST",
                access_key_secret="SK_TEST",
                keys_file=keys_file,
                host_override="127.0.0.1",
                scheme="http",
                port=srv.port,
                public_read=True,
                preserve_channels=False,
                allow_platform_drop=False,
            )

        # Default preserve_channels=True snapshots v0.0.14 into stardive/channels/windows-x64/ before updating root.
        res26 = upload_oss.publish_dir(
            dist26,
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
        assert res26["preserved_channels"] == {"windows-x64": "v0.0.14"}
        assert "/stardive/channels/windows-x64/stardive-update.json" in srv.objects
        assert "/stardive/channels/windows-x64/stardive-update.json.sig" in srv.objects

        feed = update.Feed.loopback_direct(f"http://127.0.0.1:{srv.port}/stardive", keys_file=keys_file)
        # macOS gets 0.0.26 directly from root.
        mac_chk = update.check("0.0.14", "macos-arm64", feed=feed)
        assert mac_chk["status"] == "available" and mac_chk["version"] == "0.0.26"

        # Windows MSI on 0.0.13 discovers 0.0.14 via preserved channel and downloads the immutable v0.0.14 MSI.
        win_chk = update.check("0.0.13", "windows-x64", feed=feed)
        assert win_chk["status"] == "available" and win_chk["version"] == "0.0.14"
        win_dl = update.download("0.0.13", tmp_path / "dl-win", "windows-x64", feed=feed)
        assert win_dl["status"] == "downloaded"
        assert Path(win_dl["path"]).read_bytes() == msi14.read_bytes()

        # Windows MSI already on 0.0.14 gets up_to_date (never loops downloading 0.0.14).
        win_up = update.check("0.0.14", "windows-x64", feed=feed)
        assert win_up["status"] == "up_to_date"
