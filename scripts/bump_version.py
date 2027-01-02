#!/usr/bin/env python3
"""Update release versions for mainline (pyproject.toml) or Windows desktop
(clients/windows-app/src-tauri/Cargo.toml) independently.

Usage:
    python3 scripts/bump_version.py 0.0.30
    python3 scripts/bump_version.py --windows 0.0.30
    python3 scripts/bump_version.py --check
"""

from __future__ import annotations

import argparse
import json
import plistlib
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER_RE = re.compile(r"^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})$")
WINDOWS_CARGO_REL = "clients/windows-app/src-tauri/Cargo.toml"
WINDOWS_TAURI_CONF_REL = "clients/windows-app/src-tauri/tauri.conf.json"
WINDOWS_CARGO_LOCK_REL = "clients/windows-app/src-tauri/Cargo.lock"
WINDOWS_NSI_REL = "windows-ui/Setup.nsi"


def bundle_build_number(version: str) -> str:
    """Monotonic numeric CFBundleVersion encoding (major * 10000 + minor * 100 + patch)."""
    m = SEMVER_RE.fullmatch(version)
    if not m:
        raise SystemExit(f"bump_version: expected X.Y.Z, got {version!r}")
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if minor >= 100 or patch >= 100:
        raise SystemExit(
            f"bump_version: minor and patch must be < 100 for monotonic CFBundleVersion encoding, got {version!r}"
        )
    return str(major * 10000 + minor * 100 + patch)


def _display_path(path: Path) -> Path:
    try:
        return path.relative_to(ROOT)
    except ValueError:
        return path


def _replaced_once(path: Path, pattern: str, replacement: str, *, flags: int = 0) -> str:
    text = path.read_text(encoding="utf-8")
    updated, count = re.subn(pattern, replacement, text, count=1, flags=flags)
    if count != 1:
        raise SystemExit(f"bump_version: pattern {pattern!r} matched {count} times in {_display_path(path)}")
    return updated


def _replace_once(path: Path, pattern: str, replacement: str, *, flags: int = 0) -> None:
    path.write_text(_replaced_once(path, pattern, replacement, flags=flags), encoding="utf-8")


def _updated_cargo_lock(path: Path, package_prefix: str, version: str, *, exact_name: str | None = None) -> str:
    text = path.read_text(encoding="utf-8")
    # Parse the package attributes, preserving the original lockfile text and order.
    try:
        packages = tomllib.loads(text).get("package", [])
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(f"bump_version: invalid lock file {_display_path(path)}") from exc
    blocks = re.split(r"(?m)(?=^\[\[package\]\][ \t]*$)", text)
    if len(blocks) != len(packages) + 1:
        raise SystemExit(f"bump_version: unexpected package format in {_display_path(path)}")
    changed = 0
    for idx, package in enumerate(packages, 1):
        name = package.get("name", "")
        if not name or "source" in package:
            continue
        if exact_name is not None:
            if name != exact_name:
                continue
        elif not name.startswith(package_prefix):
            continue
        block = blocks[idx]
        new_block, count = re.subn(r'^version = "[^"]+"', f'version = "{version}"', block, count=1, flags=re.M)
        if count != 1:
            raise SystemExit(f"bump_version: failed to update {name} in {_display_path(path)}")
        blocks[idx] = new_block
        changed += 1
    if changed == 0:
        raise SystemExit(f"bump_version: no matching packages updated in {_display_path(path)}")
    return "".join(blocks)


def current_version(root: Path = ROOT) -> str:
    return tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def current_windows_version(root: Path = ROOT) -> str | None:
    tauri_cargo = root / WINDOWS_CARGO_REL
    if not tauri_cargo.is_file():
        return None
    return tomllib.loads(tauri_cargo.read_text(encoding="utf-8")).get("package", {}).get("version")


def _bump_doc_versions(text: str, version: str) -> str:
    updated = re.sub(r"(StarDive )\d+\.\d+\.\d+", rf"\g<1>{version}", text)
    updated = re.sub(r"(\| 数据 \| )\d+\.\d+\.\d+( 的位置 \|)", rf"\g<1>{version}\g<2>", updated)
    updated = re.sub(r"(Release[- ]v)\d+\.\d+\.\d+", rf"\g<1>{version}", updated)
    updated = re.sub(
        r"(https://contrib\.rocks/image\?[^\"'\s]*[?&]v=)\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?",
        rf"\g<1>{version}",
        updated,
    )
    return updated


def _bump_windows_doc_links(text: str, version: str) -> str:
    return re.sub(r"(releases/tag/vwindows-)\d+\.\d+\.\d+", rf"\g<1>{version}", text)


def bump(version: str, root: Path = ROOT) -> list[str]:
    """Bump the mainline (macOS, Python core, CLI, workspace crates, docs) version.

    Leaves the independent Windows desktop app version untouched, while updating
    the local ``freefall-*`` path-dependency entries in ``src-tauri/Cargo.lock``
    so ``cargo --locked`` builds keep passing.
    """
    if not SEMVER_RE.fullmatch(version):
        raise SystemExit(f"bump_version: expected X.Y.Z, got {version!r}")
    major_minor = ".".join(version.split(".")[:2])
    build_num = bundle_build_number(version)
    touched: list[str] = []

    def track(rel: str) -> Path:
        touched.append(rel)
        return root / rel

    _replace_once(
        track("pyproject.toml"),
        r'(^\[project\]\n(?:[^\[]*\n)?version\s*=\s*)"[^"]+"',
        rf'\g<1>"{version}"',
        flags=re.M,
    )
    _replace_once(
        track("src/freefall/__init__.py"),
        r'^__version__\s*=\s*"[^"]+"',
        f'__version__ = "{version}"',
        flags=re.M,
    )
    _replace_once(
        track("clients/Cargo.toml"),
        r'(^\[workspace\.package\]\n(?:[^\[]*\n)?version\s*=\s*)"[^"]+"',
        rf'\g<1>"{version}"',
        flags=re.M,
    )
    lock = track("clients/Cargo.lock")
    lock.write_text(_updated_cargo_lock(lock, "freefall-", version), encoding="utf-8")

    plist_path = root / "app/Resources/StarDive-Info.plist"
    if plist_path.is_file():
        data = plistlib.loads(plist_path.read_bytes())
        data["CFBundleShortVersionString"] = version
        if "CFBundleVersion" in data and str(data["CFBundleVersion"]).isdigit():
            data["CFBundleVersion"] = build_num
        plist_path.write_bytes(plistlib.dumps(data, sort_keys=False))
        touched.append("app/Resources/StarDive-Info.plist")

    proto_path = root / "app/Sources/FreefallCore/Protocol.swift"
    if proto_path.is_file():
        _replace_once(proto_path, r'public static let version = "[^"]+"', f'public static let version = "{version}"')
        _replace_once(
            proto_path,
            r'public static let clientName = "StarDive\.app/[^"]+"',
            f'public static let clientName = "StarDive.app/{major_minor}"',
        )
        touched.append("app/Sources/FreefallCore/Protocol.swift")

    _replace_once(
        track("clients/windows/packaging/build-msi.ps1"),
        r'(\[string\] \$Version = )"[^"]+"',
        rf'\g<1>"{version}"',
    )
    _replace_once(
        track("clients/windows/packaging/check-msi.ps1"),
        r"out/StarDive-\d+\.\d+\.\d+-x64\.msi",
        f"out/StarDive-{version}-x64.msi",
    )

    # Keep workspace path dependencies (`freefall-*`) synced for `cargo --locked`
    # without altering `stardive-desktop`'s own independent Windows desktop version.
    tauri_lock = root / WINDOWS_CARGO_LOCK_REL
    if tauri_lock.is_file():
        tauri_lock.write_text(_updated_cargo_lock(tauri_lock, "freefall-", version), encoding="utf-8")
        touched.append(WINDOWS_CARGO_LOCK_REL)

    # Bilingual docs checked by tests/test_site_facts.py.
    for doc_rel in ("README.md", "README.zh-CN.md", "DOUBAO.zh-CN.md", "docs/llms.txt"):
        doc_path = root / doc_rel
        if not doc_path.is_file():
            continue
        text = doc_path.read_text(encoding="utf-8")
        updated = _bump_doc_versions(text, version)
        if updated != text:
            doc_path.write_text(updated, encoding="utf-8")
        touched.append(doc_rel)

    return touched


def bump_windows(version: str, root: Path = ROOT) -> list[str]:
    """Bump only the independent Windows desktop release version."""
    if not SEMVER_RE.fullmatch(version):
        raise SystemExit(f"bump_version: expected X.Y.Z, got {version!r}")
    # Validate the complete Windows edit before writing any version files.
    # In particular, a missing local lock entry must leave both manifests intact.
    updates: dict[str, str] = {}
    tauri_cargo = root / WINDOWS_CARGO_REL
    if tauri_cargo.is_file():
        manifest = _replaced_once(tauri_cargo, r'^version\s*=\s*"[^"]+"', f'version = "{version}"', flags=re.M)
        if tomllib.loads(manifest).get("package", {}).get("version") != version:
            raise SystemExit(f"bump_version: missing package version in {WINDOWS_CARGO_REL}")
        updates[WINDOWS_CARGO_REL] = manifest

    tauri_conf = root / WINDOWS_TAURI_CONF_REL
    if tauri_conf.is_file():
        config = _replaced_once(tauri_conf, r'"version"\s*:\s*"[^"]+"', f'"version":"{version}"')
        if json.loads(config).get("version") != version:
            raise SystemExit(f"bump_version: missing version in {WINDOWS_TAURI_CONF_REL}")
        updates[WINDOWS_TAURI_CONF_REL] = config

    tauri_lock = root / WINDOWS_CARGO_LOCK_REL
    if tauri_lock.is_file():
        updates[WINDOWS_CARGO_LOCK_REL] = _updated_cargo_lock(tauri_lock, "", version, exact_name="stardive-desktop")

    nsi = root / WINDOWS_NSI_REL
    if nsi.is_file():
        updates[WINDOWS_NSI_REL] = _replaced_once(
            nsi, r'!define CAPTION_VERSION "[^"]+"', f'!define CAPTION_VERSION "{version}.0"'
        )

    for doc_rel in ("README.md", "README.zh-CN.md"):
        doc_path = root / doc_rel
        if not doc_path.is_file():
            continue
        text = doc_path.read_text(encoding="utf-8")
        updated = _bump_windows_doc_links(text, version)
        if updated != text:
            updates[doc_rel] = updated

    for rel, content in updates.items():
        (root / rel).write_text(content, encoding="utf-8")
    return list(updates)


def check_versions(root: Path = ROOT) -> list[str]:
    """Verify mainline files match ``pyproject.toml`` and Windows desktop files
    match ``clients/windows-app/src-tauri/Cargo.toml`` independently."""
    ver = current_version(root)
    if not SEMVER_RE.fullmatch(ver):
        return ["pyproject.toml"]
    major_minor = ".".join(ver.split(".")[:2])
    expected_build = bundle_build_number(ver)
    problems: list[str] = []

    init_path = root / "src/freefall/__init__.py"
    if init_path.is_file():
        m = re.search(r'^__version__\s*=\s*"([^"]+)"', init_path.read_text(encoding="utf-8"), re.M)
        if not m or m.group(1) != ver:
            problems.append("src/freefall/__init__.py")

    clients_cargo = root / "clients/Cargo.toml"
    if clients_cargo.is_file():
        cargo_data = tomllib.loads(clients_cargo.read_text(encoding="utf-8"))
        if cargo_data.get("workspace", {}).get("package", {}).get("version") != ver:
            problems.append("clients/Cargo.toml")

    clients_lock = root / "clients/Cargo.lock"
    if clients_lock.is_file():
        lock_data = tomllib.loads(clients_lock.read_text(encoding="utf-8"))
        local_pkgs = [
            p for p in lock_data.get("package", []) if p.get("name", "").startswith("freefall-") and "source" not in p
        ]
        if not local_pkgs or any(p.get("version") != ver for p in local_pkgs):
            problems.append("clients/Cargo.lock")

    plist_path = root / "app/Resources/StarDive-Info.plist"
    if plist_path.is_file():
        plist_data = plistlib.loads(plist_path.read_bytes())
        if (
            plist_data.get("CFBundleShortVersionString") != ver
            or str(plist_data.get("CFBundleVersion")) != expected_build
        ):
            problems.append("app/Resources/StarDive-Info.plist")

    proto_path = root / "app/Sources/FreefallCore/Protocol.swift"
    if proto_path.is_file():
        proto_text = proto_path.read_text(encoding="utf-8")
        if re.findall(r'public static let version = "([^"]+)"', proto_text) != [ver] or re.findall(
            r'public static let clientName = "StarDive\.app/([^"]+)"', proto_text
        ) != [major_minor]:
            problems.append("app/Sources/FreefallCore/Protocol.swift")

    msi_build = root / "clients/windows/packaging/build-msi.ps1"
    if msi_build.is_file():
        m = re.search(r'\[string\] \$Version = "([^"]+)"', msi_build.read_text(encoding="utf-8"))
        if not m or m.group(1) != ver:
            problems.append("clients/windows/packaging/build-msi.ps1")

    msi_check = root / "clients/windows/packaging/check-msi.ps1"
    if msi_check.is_file():
        if re.findall(r"out/StarDive-(\d+\.\d+\.\d+)-x64\.msi", msi_check.read_text(encoding="utf-8")) != [ver]:
            problems.append("clients/windows/packaging/check-msi.ps1")

    win_ver = current_windows_version(root)
    if win_ver is not None and not SEMVER_RE.fullmatch(win_ver):
        problems.append(WINDOWS_CARGO_REL)
        win_ver = None

    tauri_conf = root / WINDOWS_TAURI_CONF_REL
    if win_ver is not None and tauri_conf.is_file():
        if json.loads(tauri_conf.read_text(encoding="utf-8")).get("version") != win_ver:
            problems.append(WINDOWS_TAURI_CONF_REL)

    tauri_lock = root / WINDOWS_CARGO_LOCK_REL
    if tauri_lock.is_file():
        lock_data = tomllib.loads(tauri_lock.read_text(encoding="utf-8"))
        desktop_pkgs = [
            p for p in lock_data.get("package", []) if p.get("name") == "stardive-desktop" and "source" not in p
        ]
        tauri_local_pkgs = [
            p for p in lock_data.get("package", []) if p.get("name", "").startswith("freefall-") and "source" not in p
        ]
        desktop_bad = win_ver is not None and (
            not desktop_pkgs or any(p.get("version") != win_ver for p in desktop_pkgs)
        )
        local_bad = any(p.get("version") != ver for p in tauri_local_pkgs)
        if desktop_bad or local_bad:
            problems.append(WINDOWS_CARGO_LOCK_REL)

    nsi = root / WINDOWS_NSI_REL
    if (
        win_ver is not None
        and nsi.is_file()
        and f'!define CAPTION_VERSION "{win_ver}.0"' not in nsi.read_text(encoding="utf-8")
    ):
        problems.append(WINDOWS_NSI_REL)

    for doc_rel in ("README.md", "README.zh-CN.md", "DOUBAO.zh-CN.md", "docs/llms.txt"):
        doc_path = root / doc_rel
        if not doc_path.is_file():
            continue
        doc_text = doc_path.read_text(encoding="utf-8")
        if ver not in doc_text:
            problems.append(doc_rel)
            continue
        if doc_rel in ("README.md", "README.zh-CN.md"):
            badges = re.findall(r"Release[- ]v(\d+\.\d+\.\d+)", doc_text)
            if badges and any(b != ver for b in badges):
                problems.append(doc_rel)
                continue
            contrib_versions = re.findall(
                r"https://contrib\.rocks/image\?[^\"'\s]*[?&]v=(\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?)",
                doc_text,
            )
            if contrib_versions and any(v != ver and not v.startswith(f"{ver}-") for v in contrib_versions):
                problems.append(doc_rel)

    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("version", nargs="?", help="New 3-part version (X.Y.Z)")
    ap.add_argument("--windows", action="store_true", help="Bump only the independent Windows desktop version")
    ap.add_argument("--check", action="store_true", help="Verify mainline and Windows desktop version files")
    args = ap.parse_args(argv)
    if args.check:
        if args.version or args.windows:
            ap.error("--check cannot be combined with a version or --windows")
        ver = current_version()
        win_ver = current_windows_version()
        print(f"pyproject.toml version: {ver}")
        if win_ver is not None:
            print(f"windows desktop version: {win_ver}")
        problems = check_versions(ROOT)
        if problems:
            print("version mismatch:", ", ".join(problems), file=sys.stderr)
            return 1
        print("version check: ok")
        return 0
    if not args.version:
        ap.error("specify a version (e.g. 0.0.30) or --check")
    if args.windows:
        touched = bump_windows(args.version)
        print(f"bumped Windows desktop to {args.version} across {len(touched)} files:")
    else:
        touched = bump(args.version)
        print(f"bumped to {args.version} across {len(touched)} files:")
    for rel in touched:
        print(f"  {rel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
