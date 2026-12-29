"""Minimal stdlib-only bootstrapper for bundled StarDive brains (macOS / Windows / Linux).

Runs inside the signed/bundled interpreter with ``-I -B`` so external ``PYTHON*``
variables, user site-packages and the working directory never enter ``sys.path``.
When a verified, healthy brain hot-update overlay exists for this exact bundled
version and locked dependency set, prepends that overlay directory to ``sys.path``
before invoking the requested module or script.

Never mutates the signed app bundle. Any invalid metadata, symlink, native
binary inside the overlay, version/dependency mismatch, or repeated startup
failure falls back automatically to the bundled ``site-packages/freefall``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import importlib.util
import json
import os
import re
import runpy
import sys
import tarfile
import tempfile
from pathlib import Path

MAX_ACTIVE_BYTES = 64 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
MAX_SIGNATURE_BYTES = 4 * 1024
MAX_HOTFIX_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_FILES = 2000
MAX_ARCHIVE_MEMBER_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 128 * 1024 * 1024
_HASH_CHUNK_BYTES = 64 * 1024
MAX_FAILURES = 2
FORBIDDEN_SUFFIXES = frozenset({".so", ".dylib", ".pyd", ".dll", ".exe", ".com", ".bat", ".cmd", ".ps1"})
PATCH_VERSION_RE = re.compile(r"^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})(?:\.(0|[1-9]\d{0,5}))?$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.tar\.gz$")
HOTFIX_MANIFEST_NAME = "stardive-hotfix.json"
HOTFIX_SIGNATURE_NAME = "stardive-hotfix.json.sig"


def parse_patch_version(text: object) -> tuple[int, int, int, int] | None:
    if not isinstance(text, str):
        return None
    m = PATCH_VERSION_RE.fullmatch(text.strip())
    if not m:
        return None
    a, b, c = int(m.group(1)), int(m.group(2)), int(m.group(3))
    d = int(m.group(4)) if m.group(4) is not None else 0
    return (a, b, c, d)


def default_patch_root() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "StarDive" / "brain-patches"
    if sys.platform == "win32":
        return Path.home() / ".stardive" / "brain-patches"
    return Path.home() / ".local" / "share" / "stardive" / "brain-patches"


def read_bundled_manifest(brain_dir: Path) -> tuple[str, str]:
    manifest_path = brain_dir / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return "", ""
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    ff = data.get("freefall")
    version = ff.get("version", "") if isinstance(ff, dict) else ""
    deps_sha = data.get("deps_sha256", "")
    return (version if isinstance(version, str) else ""), (deps_sha if isinstance(deps_sha, str) else "")


def _safe_overlay_dir(patch_root: Path, rel_path: str) -> Path | None:
    if not isinstance(rel_path, str) or not rel_path.strip():
        return None
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts or len(rel.parts) < 2 or rel.parts[0] != "versions":
        return None
    versions_root = patch_root / "versions"
    if not versions_root.is_dir() or versions_root.is_symlink():
        return None
    candidate = patch_root / rel
    try:
        resolved_root = versions_root.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if resolved_root not in resolved.parents:
        return None
    if not (resolved / "freefall" / "__init__.py").is_file():
        return None
    # Reject symlinks and compiled/executable files inside the pure-Python overlay.
    cur = candidate
    while cur != patch_root and cur != cur.parent:
        if cur.is_symlink():
            return None
        cur = cur.parent
    for entry in resolved.rglob("*"):
        if entry.is_symlink():
            return None
        if entry.is_file() and entry.suffix.lower() in FORBIDDEN_SUFFIXES:
            return None
    return resolved


def _load_active(patch_root: Path) -> dict | None:
    active_path = patch_root / "active.json"
    if not active_path.is_file() or active_path.is_symlink():
        return None
    try:
        if active_path.stat().st_size > MAX_ACTIVE_BYTES:
            return None
        data = json.loads(active_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _save_json_atomic(patch_root: Path, filename: str, data: dict) -> None:
    target = patch_root / filename
    try:
        patch_root.mkdir(parents=True, exist_ok=True)
        raw = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
        with tempfile.NamedTemporaryFile(dir=patch_root, prefix=f".{filename}-", suffix=".tmp", delete=False) as fh:
            fh.write(raw)
            tmp_name = fh.name
        try:
            if os.name != "nt":
                os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, target)
        finally:
            Path(tmp_name).unlink(missing_ok=True)
    except OSError:
        pass


def _save_active(patch_root: Path, data: dict) -> None:
    _save_json_atomic(patch_root, "active.json", data)


def _save_runtime(patch_root: Path, data: dict) -> None:
    _save_json_atomic(patch_root, "runtime.json", data)


def _clear_active(patch_root: Path) -> None:
    try:
        (patch_root / "active.json").unlink(missing_ok=True)
    except OSError:
        pass


def _read_regular_bytes(path: Path, max_bytes: int) -> bytes | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        st = path.lstat()
        if st.st_size < 0 or st.st_size > max_bytes:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _load_trusted_keys(brain_dir: Path | None = None, keys_file: Path | None = None) -> list[bytes]:
    candidates: list[Path] = []
    if keys_file is not None:
        candidates.append(keys_file)
    else:
        if brain_dir is not None:
            candidates.append(brain_dir / "update_keys.json")
        spec = importlib.util.find_spec("freefall")
        if spec and spec.origin:
            candidates.append(Path(spec.origin).with_name("update_keys.json"))
    for path in candidates:
        raw = _read_regular_bytes(path, MAX_ACTIVE_BYTES)
        if raw is None:
            continue
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return []
        if not isinstance(data, dict) or data.get("schema") != 1:
            return []
        entries = data.get("keys")
        if not isinstance(entries, list):
            return []
        keys: list[bytes] = []
        for item in entries:
            if not isinstance(item, dict) or not isinstance(item.get("ed25519"), str):
                continue
            try:
                key_bytes = base64.b64decode(item["ed25519"].strip().encode("ascii"), validate=True)
            except (UnicodeEncodeError, binascii.Error, ValueError):
                continue
            if len(key_bytes) == 32:
                keys.append(key_bytes)
        return keys
    return []


def _verify_ed25519(manifest_raw: bytes, sig_raw: bytes, keys: list[bytes]) -> bool:
    if not keys:
        return False
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except Exception:
        return False
    try:
        sig = base64.b64decode(b"".join(sig_raw.split()), validate=True)
    except (binascii.Error, ValueError):
        return False
    if len(sig) != 64:
        return False
    for key in keys:
        try:
            Ed25519PublicKey.from_public_bytes(key).verify(sig, manifest_raw)
            return True
        except InvalidSignature:
            continue
        except Exception:
            continue
    return False


def _platform_prefix() -> str:
    if sys.platform == "darwin":
        return "macos-"
    if sys.platform == "win32":
        return "windows-"
    if sys.platform.startswith("linux"):
        return "linux-"
    return ""


def _sha256_file(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(_HASH_CHUNK_BYTES)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _archive_file_hashes(archive_path: Path) -> dict[str, str] | None:
    hashes: dict[str, str] = {}
    entries = 0
    total_bytes = 0
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf:
                entries += 1
                if entries > MAX_ARCHIVE_FILES * 2:
                    return None
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    return None
                if member.isdir():
                    continue
                if not member.isfile():
                    return None
                if len(hashes) >= MAX_ARCHIVE_FILES:
                    return None
                if member.size < 0 or member.size > MAX_ARCHIVE_MEMBER_BYTES:
                    return None
                rel = Path(member.name)
                if rel.is_absolute() or ".." in rel.parts or not rel.parts or rel.parts[0] != "freefall":
                    return None
                if rel.suffix.lower() in FORBIDDEN_SUFFIXES:
                    return None
                rel_posix = "/".join(rel.parts)
                if rel_posix in hashes:
                    return None
                src = tf.extractfile(member)
                if src is None:
                    return None
                h = hashlib.sha256()
                member_bytes = 0
                with src:
                    while True:
                        chunk = src.read(_HASH_CHUNK_BYTES)
                        if not chunk:
                            break
                        member_bytes += len(chunk)
                        if member_bytes > MAX_ARCHIVE_MEMBER_BYTES:
                            return None
                        total_bytes += len(chunk)
                        if total_bytes > MAX_ARCHIVE_TOTAL_BYTES:
                            return None
                        h.update(chunk)
                hashes[rel_posix] = h.hexdigest()
    except (OSError, tarfile.TarError, EOFError):
        return None
    if "freefall/__init__.py" not in hashes:
        return None
    return hashes


def _overlay_file_hashes(overlay: Path) -> dict[str, str] | None:
    hashes: dict[str, str] = {}
    try:
        for entry in overlay.rglob("*"):
            if entry.is_symlink():
                return None
            if entry.is_dir():
                continue
            if not entry.is_file():
                return None
            if entry.suffix.lower() in FORBIDDEN_SUFFIXES:
                return None
            rel = entry.relative_to(overlay)
            if not rel.parts or rel.parts[0] != "freefall":
                return None
            if len(hashes) >= MAX_ARCHIVE_FILES:
                return None
            digest = _sha256_file(entry)
            if digest is None:
                return None
            hashes["/".join(rel.parts)] = digest
    except OSError:
        return None
    return hashes


def _verify_overlay_signature_and_tree(
    patch_root: Path,
    overlay: Path,
    active: dict,
    bundled_version: str,
    deps_sha256: str,
    *,
    brain_dir: Path | None = None,
    keys_file: Path | None = None,
) -> bool:
    patch_version = str(active.get("patch_version") or "").strip()
    if not patch_version:
        return False
    verified_root = patch_root / "verified"
    if not verified_root.is_dir() or verified_root.is_symlink():
        return False
    verified_dir = verified_root / patch_version
    if not verified_dir.is_dir() or verified_dir.is_symlink():
        return False
    try:
        resolved_vroot = verified_root.resolve(strict=True)
        resolved_vdir = verified_dir.resolve(strict=True)
    except OSError:
        return False
    if resolved_vroot not in resolved_vdir.parents:
        return False

    manifest_raw = _read_regular_bytes(resolved_vdir / HOTFIX_MANIFEST_NAME, MAX_MANIFEST_BYTES)
    sig_raw = _read_regular_bytes(resolved_vdir / HOTFIX_SIGNATURE_NAME, MAX_SIGNATURE_BYTES)
    if manifest_raw is None or sig_raw is None:
        return False

    keys = _load_trusted_keys(brain_dir=brain_dir, keys_file=keys_file)
    if not _verify_ed25519(manifest_raw, sig_raw, keys):
        return False

    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(manifest, dict) or manifest.get("schema") != 1:
        return False
    if manifest.get("version") != patch_version or manifest.get("tag") != f"v{patch_version}":
        return False

    base_v = parse_patch_version(bundled_version)
    min_shell_v = parse_patch_version(manifest.get("min_shell_version"))
    if base_v is None or min_shell_v is None or base_v < min_shell_v:
        return False

    deps_map = manifest.get("deps_sha256")
    if not isinstance(deps_map, dict) or not deps_map:
        return False
    prefix = _platform_prefix()
    matched_deps = False
    for plat, digest in deps_map.items():
        if not isinstance(plat, str) or not isinstance(digest, str):
            continue
        if prefix and not plat.startswith(prefix):
            continue
        if digest.lower() == deps_sha256.lower():
            matched_deps = True
            break
    if not matched_deps:
        return False

    asset = manifest.get("asset")
    if not isinstance(asset, dict):
        return False
    asset_name = asset.get("name")
    asset_sha = asset.get("sha256")
    asset_size = asset.get("size")
    if (
        not isinstance(asset_name, str)
        or not ASSET_NAME_RE.fullmatch(asset_name)
        or ".." in asset_name
        or not isinstance(asset_sha, str)
        or not SHA256_HEX_RE.fullmatch(asset_sha)
        or not isinstance(asset_size, int)
        or isinstance(asset_size, bool)
        or not 0 < asset_size <= MAX_HOTFIX_BYTES
    ):
        return False
    active_sha = active.get("sha256")
    if isinstance(active_sha, str) and active_sha and active_sha.lower() != asset_sha.lower():
        return False

    archive_path = resolved_vdir / asset_name
    if archive_path.is_symlink() or not archive_path.is_file():
        return False
    try:
        if archive_path.lstat().st_size != asset_size:
            return False
    except OSError:
        return False
    if _sha256_file(archive_path) != asset_sha.lower():
        return False

    expected_hashes = _archive_file_hashes(archive_path)
    if expected_hashes is None:
        return False
    actual_hashes = _overlay_file_hashes(overlay)
    if actual_hashes is None:
        return False
    return actual_hashes == expected_hashes


def select_overlay(
    patch_root: Path,
    bundled_version: str,
    deps_sha256: str,
    *,
    brain_dir: Path | None = None,
    keys_file: Path | None = None,
) -> tuple[Path | None, dict | None]:
    active = _load_active(patch_root)
    if active is None or active.get("schema") != 1:
        return None, None
    if not bundled_version or not deps_sha256:
        return None, None
    if active.get("base_version") != bundled_version:
        return None, None
    if active.get("deps_sha256") != deps_sha256:
        return None, None
    failures = active.get("failures", 0)
    if not isinstance(failures, int) or isinstance(failures, bool) or failures >= MAX_FAILURES:
        return None, None
    base_v = parse_patch_version(bundled_version)
    patch_v = parse_patch_version(active.get("patch_version"))
    if base_v is None or patch_v is None or patch_v <= base_v:
        return None, None
    overlay = _safe_overlay_dir(patch_root, str(active.get("path") or ""))
    if overlay is None:
        return None, None
    if not _verify_overlay_signature_and_tree(
        patch_root,
        overlay,
        active,
        bundled_version,
        deps_sha256,
        brain_dir=brain_dir,
        keys_file=keys_file,
    ):
        return None, None
    return overlay, active


def _record_patch_failure(patch_root: Path, active: dict) -> int:
    raw = active.get("failures", 0)
    prev = raw if isinstance(raw, int) and not isinstance(raw, bool) else MAX_FAILURES
    failures = prev + 1
    if failures >= MAX_FAILURES:
        _clear_active(patch_root)
        return failures
    updated = dict(active)
    updated["failures"] = failures
    updated["healthy"] = False
    _save_active(patch_root, updated)
    return failures


def _clear_freefall_modules() -> None:
    for name in [k for k in sys.modules if k == "freefall" or k.startswith("freefall.")]:
        sys.modules.pop(name, None)


def _load_console_entry(name: str):
    import importlib.metadata

    eps = importlib.metadata.entry_points(group="console_scripts", name=name)
    for ep in eps:
        return ep.load()
    if name in ("stardive", "seeddive", "freefall"):
        from freefall.cli import main as cli_main

        return cli_main
    raise ImportError(f"console script entry point {name!r} not found")


def _dispatch(mode: str, target: str, rest: list[str]) -> int:
    if mode == "-m":
        sys.argv = [target, *rest]
        runpy.run_module(target, run_name="__main__", alter_sys=True)
        return 0
    if mode == "entry":
        sys.argv = [target, *rest]
        fn = _load_console_entry(target)
        code = fn()
        return int(code or 0)
    script_path = str(Path(target).resolve())
    script_dir = str(Path(script_path).parent)
    if script_dir not in sys.path:
        sys.path.append(script_dir)
    sys.argv = [script_path, *rest]
    runpy.run_path(script_path, run_name="__main__")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    patch_root: Path | None = None
    no_patch = False
    idx = 0
    while idx < len(args):
        if args[idx] == "--patch-root" and idx + 1 < len(args):
            patch_root = Path(args[idx + 1]).expanduser()
            idx += 2
        elif args[idx] == "--no-patch":
            no_patch = True
            idx += 1
        else:
            break
    remaining = args[idx:]
    if not remaining:
        sys.stderr.write("usage: boot.py [--patch-root DIR] [--no-patch] (-m MODULE | stardive | SCRIPT) [ARGS...]\n")
        return 2
    if remaining[0] == "-m":
        if len(remaining) < 2:
            sys.stderr.write("error: -m requires a module name\n")
            return 2
        mode, target, rest = "-m", remaining[1], remaining[2:]
    elif remaining[0] == "stardive":
        mode, target, rest = "entry", "stardive", remaining[1:]
    else:
        mode, target, rest = "script", remaining[0], remaining[1:]

    brain_dir = Path(__file__).resolve().parent
    bundled_version, deps_sha256 = read_bundled_manifest(brain_dir)
    root = patch_root or default_patch_root()

    if bundled_version:
        os.environ["STARDIVE_BUNDLED_VERSION"] = bundled_version
    if deps_sha256:
        os.environ["STARDIVE_BUNDLED_DEPS_SHA256"] = deps_sha256
    os.environ["STARDIVE_PATCH_ROOT"] = str(root)

    overlay: Path | None = None
    active: dict | None = None
    if not no_patch:
        overlay, active = select_overlay(root, bundled_version, deps_sha256, brain_dir=brain_dir)

    if overlay is not None and active is not None:
        # A signed code update replaces the entire freefall package. Preserve
        # the distribution policy of this interpreter before changing sys.path.
        spec = importlib.util.find_spec("freefall")
        if spec and spec.origin:
            marker = Path(spec.origin).with_name("build-edition.txt")
            if marker.is_file() and marker.read_text(encoding="ascii").strip() != "opensource":
                os.environ["STARDIVE_EDITION"] = "official"
        overlay_str = str(overlay)
        patch_version = str(active["patch_version"])
        sys.path.insert(0, overlay_str)
        os.environ["STARDIVE_PATCH_VERSION"] = patch_version
        os.environ.pop("STARDIVE_PATCH_FALLBACK", None)
        _save_runtime(
            root,
            {
                "schema": 1,
                "pid": os.getpid(),
                "patch_version": patch_version,
                "fallback": False,
                "fallback_from": None,
                "rolled_back": False,
                "to_version": None,
            },
        )
        try:
            return _dispatch(mode, target, rest)
        except (ImportError, SyntaxError) as exc:
            # Immediate safe fallback if a newly applied hotfix cannot even import.
            failures = _record_patch_failure(root, active)
            rolled_back = failures >= MAX_FAILURES
            if overlay_str in sys.path:
                sys.path.remove(overlay_str)
            os.environ.pop("STARDIVE_PATCH_VERSION", None)
            os.environ["STARDIVE_PATCH_FALLBACK"] = patch_version
            _save_runtime(
                root,
                {
                    "schema": 1,
                    "pid": os.getpid(),
                    "patch_version": None,
                    "fallback": True,
                    "fallback_from": patch_version,
                    "rolled_back": rolled_back,
                    "to_version": active.get("base_version") if rolled_back else None,
                },
            )
            _clear_freefall_modules()
            rollback_note = " (rolled back active hotfix)" if rolled_back else ""
            sys.stderr.write(
                f"note: StarDive brain hotfix {patch_version} failed to load ({type(exc).__name__}); "
                f"falling back to bundled brain{rollback_note}\n"
            )
            sys.stderr.flush()
            return _dispatch(mode, target, rest)

    os.environ.pop("STARDIVE_PATCH_VERSION", None)
    os.environ.pop("STARDIVE_PATCH_FALLBACK", None)
    if not no_patch and (root / "active.json").is_file():
        _save_runtime(
            root,
            {
                "schema": 1,
                "pid": os.getpid(),
                "patch_version": None,
                "fallback": True,
                "fallback_from": None,
                "rolled_back": False,
                "to_version": None,
            },
        )
    return _dispatch(mode, target, rest)


if __name__ == "__main__":
    raise SystemExit(main())
