#!/usr/bin/env python3
"""Contract & bidirectional Mac<->Windows parity guard for PRs. Stdlib only.

Enforces three rules with zero false positives when configured as a GitHub
Required Check:

  Rule 1 (Contracted-Surface Sync):
    Changes to contracted production surfaces must either update
    `docs/design/client-contract.md` or `protocol/client-contract/*`, OR carry
    an explicit non-placeholder `Contract-Impact: none — <reason>` declaration
    in the PR body.

  Rule 2 (Bidirectional Mac <-> Windows Parity, Scheme A):
    Single-platform changes to macOS or Windows product surfaces must either
    touch the peer platform in the same PR, register the gap in
    `protocol/client-contract/parity_matrix.json`, OR carry an explicit
    non-placeholder `Parity-Impact: none — <reason>` declaration in the PR body.

  Rule 3 (`parity_matrix.json` Integrity):
    When `protocol/client-contract/parity_matrix.json` exists in the repo,
    validates its schema, unique capability IDs, platform statuses, pending
    metadata (`reason`, `tracking`), and existence of every listed `code`/`tests`
    relative path.

On non-PR events (`push`, `workflow_dispatch`, `local`) without explicit file
arguments, only Rule 3 runs and exits 0 cleanly.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent

CONTRACT_DOC_PATH = "docs/design/client-contract.md"
CONTRACT_FIXTURE_PREFIX = "protocol/client-contract/"
PARITY_MATRIX_REL = "protocol/client-contract/parity_matrix.json"

CONTRACTED_EXACT: frozenset[str] = frozenset(
    {
        "protocol/freefall-protocol.v1.json",
        "src/freefall/commands.py",
        "src/freefall/config.py",
        "src/freefall/act/events.py",
        "src/freefall/act/keys.py",
        "src/freefall/server/dispatch.py",
        "src/freefall/server/action_approval.py",
        "src/freefall/server/session.py",
        "src/freefall/server/windows_memory.py",
        "src/freefall/server/__init__.py",
        "src/freefall/live/qwen_direct.py",
        "src/freefall/live/seed_trace.py",
        "src/freefall/raixis_auth.py",
        "src/freefall/redact.py",
        "src/freefall/secrets_store.py",
        "src/freefall/hotfix.py",
        "scripts/brain_boot.py",
        "app/Sources/FreefallCore/Protocol.swift",
        "app/Sources/FreefallCore/Commands.swift",
        "app/Sources/FreefallCore/EventPlan.swift",
        "app/Sources/FreefallCore/Keys.swift",
        "app/Sources/FreefallCore/FinalReviewGate.swift",
        "app/Sources/FreefallCore/Safety.swift",
        "app/Sources/FreefallCore/EndpointIntegrity.swift",
        "app/Sources/FreefallCore/Disclosure.swift",
        "app/Sources/FreefallCore/BrainLaunch.swift",
        "app/Sources/FreefallClient/ClientSession.swift",
        "app/Sources/FreefallClient/Executor.swift",
        "app/Sources/FreefallClient/LocalAXGuard.swift",
        "app/Sources/FreefallClient/SecureFieldMask.swift",
        "app/Sources/FreefallClient/BrainProcess.swift",
        "clients/core/src/lines.rs",
        "clients/core/src/plan.rs",
        "clients/core/src/final_gate.rs",
        "clients/core/src/safety.rs",
        "clients/core/src/ax_guard.rs",
        "clients/core/src/privacy.rs",
        "clients/core/src/pacing.rs",
        "clients/core/src/backpressure.rs",
        "clients/core/src/disclosure.rs",
        "clients/core/src/session.rs",
        "clients/windows/src/win/review.rs",
        "clients/windows/src/win/ax_guard.rs",
        "clients/windows/src/win/input.rs",
        "clients/windows/src/win/probe.rs",
        "clients/windows/src/win/monitor.rs",
        "clients/windows/src/keys.rs",
        "clients/windows/src/background.rs",
        "clients/windows-app/src-tauri/src/session_host.rs",
        "clients/windows-app/src-tauri/src/brain_manager.rs",
        "clients/windows-app/src-tauri/src/session_lock.rs",
    }
)

CONTRACTED_PREFIXES: tuple[str, ...] = (
    "src/freefall/safety/",
    "clients/protocol/src/",
    "clients/core/src/session/",
    "clients/brain/gate/src/",
    "clients/brain/lines/src/",
)

MACOS_PARITY_PATHS: tuple[str, ...] = (
    "app/Sources/FreefallCore/",
    "app/Sources/FreefallClient/",
    "app/Sources/FreefallApp/",
)

WINDOWS_PARITY_PATHS: tuple[str, ...] = (
    "clients/core/src/",
    "clients/windows/src/",
    "clients/windows-app/src-tauri/src/",
    "clients/windows-app/ui/",
)

_NON_PRODUCTION_ASSET_SUFFIXES: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".svg",
        ".ico",
        ".icns",
        ".pdf",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".car",
        ".mp3",
        ".wav",
        ".m4a",
        ".mp4",
        ".mov",
        ".zip",
        ".dmg",
        ".msi",
        ".exe",
    }
)

_NON_PRODUCTION_EXACT: frozenset[str] = frozenset(
    {
        "clients/windows/src/bin/fixture.rs",
    }
)

_NON_PRODUCTION_FILENAMES: frozenset[str] = frozenset(
    {
        "tests.rs",
        "build.rs",
        "Info.plist",
        "Package.swift",
        "CMakeLists.txt",
    }
)

_LINE_PREFIX = r"^\s*(?:>\s*)*(?:[-*+]\s+(?:\[[xX ]\]\s+)?)?"
_INLINE_WRAP = r"(?:\*\*|__|`|\*)?"
_SEP_RUN = r"[—–\-:：][—–\-:：\s]*"

CONTRACT_IMPACT_RE = re.compile(
    rf"(?im){_LINE_PREFIX}{_INLINE_WRAP}Contract-Impact{_INLINE_WRAP}\s*[:：]{_INLINE_WRAP}"
    rf"\s*{_INLINE_WRAP}none{_INLINE_WRAP}\s*{_SEP_RUN}(.+?)\s*$"
)
PARITY_IMPACT_RE = re.compile(
    rf"(?im){_LINE_PREFIX}{_INLINE_WRAP}Parity-Impact{_INLINE_WRAP}\s*[:：]{_INLINE_WRAP}"
    rf"\s*{_INLINE_WRAP}none{_INLINE_WRAP}\s*{_SEP_RUN}(.+?)\s*$"
)

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TRIM_CHARS = " \t\r\n*_~`—–-:：.。!！?？,;；/\\|"
_LEADING_PLACEHOLDER_RE = re.compile(r"(?i)^(?:(?:todo|tbd|fixme|wip)\b|(?:待补充|待定|暂无|占位符))")
_WRAPPED_PLACEHOLDER_RE = re.compile(r"^(?:<[^>]+>|\[[^\]]+\])$")
_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")
_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]+")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_REPEATED_PLACEHOLDER_RE = re.compile(
    r"^(?:todo|tbd|fixme|wip|na|none|nil|null|placeholder|reason|xxx|待补充|待定|暂无|占位符|无|略)+$"
)

_PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {
        "todo",
        "tbd",
        "fixme",
        "wip",
        "na",
        "n",
        "a",
        "none",
        "nil",
        "null",
        "placeholder",
        "reason",
        "xxx",
        "无",
        "暂无",
        "待定",
        "待补充",
        "略",
    }
)

VALID_PARITY_STATUSES: frozenset[str] = frozenset({"implemented", "pending", "platform_na"})


class GuardResult:
    def __init__(self, errors: list[str] | None = None, notes: list[str] | None = None) -> None:
        self.errors: list[str] = list(errors) if errors else []
        self.notes: list[str] = list(notes) if notes else []

    @property
    def ok(self) -> bool:
        return not self.errors


def normalize_path(path: str, *, strip_whitespace: bool = True) -> str:
    cleaned = path.strip() if strip_whitespace else path
    cleaned = cleaned.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _is_non_production_file(path: str) -> bool:
    if path in _NON_PRODUCTION_EXACT:
        return True
    p = Path(path)
    name = p.name
    if name in _NON_PRODUCTION_FILENAMES or name.endswith(("_tests.rs", "_test.rs")):
        return True
    if p.suffix.lower() in _NON_PRODUCTION_ASSET_SUFFIXES:
        return True
    if any(part.endswith(".xcassets") for part in p.parts):
        return True
    return False


def is_contracted_path(path: str) -> bool:
    norm = normalize_path(path)
    if not norm or _is_non_production_file(norm):
        return False
    if norm in CONTRACTED_EXACT:
        return True
    return any(norm.startswith(prefix) for prefix in CONTRACTED_PREFIXES)


def is_contract_spec_path(path: str) -> bool:
    norm = normalize_path(path)
    return norm == CONTRACT_DOC_PATH or norm.startswith(CONTRACT_FIXTURE_PREFIX)


def is_macos_parity_path(path: str) -> bool:
    norm = normalize_path(path)
    if not norm or _is_non_production_file(norm):
        return False
    return any(norm.startswith(prefix) for prefix in MACOS_PARITY_PATHS)


def is_windows_parity_path(path: str) -> bool:
    norm = normalize_path(path)
    if not norm or _is_non_production_file(norm):
        return False
    return any(norm.startswith(prefix) for prefix in WINDOWS_PARITY_PATHS)


def _strip_html_comments(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return _HTML_COMMENT_RE.sub("", normalized)


def _is_valid_reason(raw: str) -> bool:
    reason = raw.strip().strip(_TRIM_CHARS)
    if len(reason) < 10:
        return False
    if _WRAPPED_PLACEHOLDER_RE.fullmatch(reason):
        return False
    if not _WORD_CHAR_RE.search(reason):
        return False
    compact = re.sub(r"\s+", "", reason.lower())
    if len(set(compact)) < 3:
        return False
    if _LEADING_PLACEHOLDER_RE.match(reason):
        return False
    tokens = _WORD_TOKEN_RE.findall(reason.lower())
    if not tokens or all(tok in _PLACEHOLDER_TOKENS or _REPEATED_PLACEHOLDER_RE.fullmatch(tok) for tok in tokens):
        return False
    return True


def _is_valid_tracking(raw: str) -> bool:
    val = raw.strip().strip(_TRIM_CHARS)
    if not val:
        return False
    if _WRAPPED_PLACEHOLDER_RE.fullmatch(val):
        return False
    if _LEADING_PLACEHOLDER_RE.match(val):
        return False
    tokens = _WORD_TOKEN_RE.findall(val.lower())
    if not tokens or all(tok in _PLACEHOLDER_TOKENS or _REPEATED_PLACEHOLDER_RE.fullmatch(tok) for tok in tokens):
        return False
    return True


def has_valid_contract_impact_none(pr_body: str) -> bool:
    cleaned = _strip_html_comments(pr_body or "")
    return any(_is_valid_reason(match.group(1)) for match in CONTRACT_IMPACT_RE.finditer(cleaned))


def has_valid_parity_impact_none(pr_body: str) -> bool:
    cleaned = _strip_html_comments(pr_body or "")
    return any(_is_valid_reason(match.group(1)) for match in PARITY_IMPACT_RE.finditer(cleaned))


def _validate_relative_paths(
    container: dict,
    owner_label: str,
    repo_root: Path,
    resolved_root: Path,
    errors: list[str],
) -> None:
    for field_name in ("code", "tests"):
        if field_name not in container or container[field_name] is None:
            continue
        entries = container[field_name]
        if not isinstance(entries, list):
            errors.append(f"{PARITY_MATRIX_REL}: {owner_label}.{field_name} must be a list of relative paths")
            continue
        for idx, raw_path in enumerate(entries):
            loc = f"{owner_label}.{field_name}[{idx}]"
            if not isinstance(raw_path, str) or not raw_path.strip():
                errors.append(f"{PARITY_MATRIX_REL}: {loc} must be a non-empty relative path string")
                continue
            rel = raw_path.strip()
            p = Path(rel)
            if "\\" in rel or p.is_absolute() or rel.startswith("/") or _WIN_DRIVE_RE.match(rel) or ".." in p.parts:
                errors.append(f"{PARITY_MATRIX_REL}: {loc} must be a repo-relative path without '..': {rel!r}")
                continue
            target = repo_root / p
            try:
                resolved_target = target.resolve()
            except OSError as exc:
                errors.append(f"{PARITY_MATRIX_REL}: {loc} could not be resolved ({rel!r}): {exc}")
                continue
            if not resolved_target.is_relative_to(resolved_root):
                errors.append(f"{PARITY_MATRIX_REL}: {loc} escapes repository root: {rel!r}")
                continue
            if resolved_target == resolved_root:
                errors.append(
                    f"{PARITY_MATRIX_REL}: {loc} must reference a specific file or subdirectory, not repo root: {rel!r}"
                )
                continue
            if not target.exists():
                errors.append(f"{PARITY_MATRIX_REL}: {loc} does not exist in repo: {rel!r}")


def validate_parity_matrix(repo_root: Path) -> list[str]:
    matrix_path = repo_root / PARITY_MATRIX_REL
    if not matrix_path.is_file():
        return []

    errors: list[str] = []
    try:
        data = json.loads(matrix_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{PARITY_MATRIX_REL}: invalid JSON: {exc}"]

    if not isinstance(data, dict):
        return [f"{PARITY_MATRIX_REL}: root must be a JSON object"]

    schema = data.get("schema")
    if type(schema) is not int or schema != 1:
        errors.append(f"{PARITY_MATRIX_REL}: schema must be integer 1 (got {schema!r})")

    capabilities = data.get("capabilities")
    if not isinstance(capabilities, list) or not capabilities:
        errors.append(f"{PARITY_MATRIX_REL}: capabilities must be a non-empty list")
        return errors

    resolved_root = repo_root.resolve()
    seen_ids: set[str] = set()

    for idx, cap in enumerate(capabilities):
        if not isinstance(cap, dict):
            errors.append(f"{PARITY_MATRIX_REL}: capabilities[{idx}] must be a JSON object")
            continue

        cap_id = cap.get("id")
        if not isinstance(cap_id, str) or not cap_id.strip():
            errors.append(f"{PARITY_MATRIX_REL}: capabilities[{idx}].id must be a non-empty string")
            label = f"capabilities[{idx}]"
        else:
            cap_id = cap_id.strip()
            label = f"capabilities[{cap_id!r}]"
            if cap_id in seen_ids:
                errors.append(f"{PARITY_MATRIX_REL}: duplicate capability id {cap_id!r}")
            seen_ids.add(cap_id)

        _validate_relative_paths(cap, label, repo_root, resolved_root, errors)

        brain_entry = cap.get("brain")
        if isinstance(brain_entry, dict):
            _validate_relative_paths(brain_entry, f"{label}.brain", repo_root, resolved_root, errors)

        for platform in ("macos", "windows"):
            entry = cap.get(platform)
            if not isinstance(entry, dict):
                errors.append(f"{PARITY_MATRIX_REL}: {label}.{platform} must be a JSON object")
                continue
            status = entry.get("status")
            if not isinstance(status, str) or status not in VALID_PARITY_STATUSES:
                allowed = ", ".join(sorted(VALID_PARITY_STATUSES))
                errors.append(f"{PARITY_MATRIX_REL}: {label}.{platform}.status={status!r} must be one of: {allowed}")
            elif status == "pending":
                reason = entry.get("reason")
                if not isinstance(reason, str) or not _is_valid_reason(reason):
                    errors.append(
                        f"{PARITY_MATRIX_REL}: {label}.{platform} has status='pending' and requires "
                        f"a non-placeholder reason (>= 10 chars)"
                    )
                tracking = entry.get("tracking")
                if not isinstance(tracking, str) or not _is_valid_tracking(tracking):
                    errors.append(
                        f"{PARITY_MATRIX_REL}: {label}.{platform} has status='pending' and requires "
                        f"a non-placeholder tracking reference"
                    )
            elif status == "platform_na":
                reason = entry.get("reason")
                if not isinstance(reason, str) or not _is_valid_reason(reason):
                    errors.append(
                        f"{PARITY_MATRIX_REL}: {label}.{platform} has status='platform_na' and requires "
                        f"a non-placeholder reason (>= 10 chars)"
                    )
            _validate_relative_paths(entry, f"{label}.{platform}", repo_root, resolved_root, errors)

    return errors


def evaluate_guard(files: list[str], pr_body: str, repo_root: Path) -> GuardResult:
    norm_files = sorted({normalize_path(p) for p in files if normalize_path(p)})
    result = GuardResult()

    # Rule 1: Contracted-Surface Sync
    contracted_hits = [p for p in norm_files if is_contracted_path(p)]
    if contracted_hits:
        has_contract_update = any(is_contract_spec_path(p) for p in norm_files)
        if not has_contract_update and not has_valid_contract_impact_none(pr_body):
            hit_lines = "\n".join(f"  - {p}" for p in contracted_hits)
            result.errors.append(
                "Rule 1 (Contracted-Surface Sync) failed: PR modifies contracted production file(s) "
                "without updating the contract or declaring no contract impact.\n"
                f"Triggering file(s):\n{hit_lines}\n"
                "Fix: EITHER update `docs/design/client-contract.md` or fixtures under "
                "`protocol/client-contract/`, OR add this line to your PR description:\n"
                "  Contract-Impact: none — <at least 10 chars explaining why contract behavior is unchanged>"
            )

    matrix_path = repo_root / PARITY_MATRIX_REL
    matrix_exists = matrix_path.is_file()

    # Rule 2: Bidirectional Mac <-> Windows Parity (Scheme A)
    macos_hits = [p for p in norm_files if is_macos_parity_path(p)]
    windows_hits = [p for p in norm_files if is_windows_parity_path(p)]
    if bool(macos_hits) != bool(windows_hits):
        has_matrix_update = PARITY_MATRIX_REL in norm_files and matrix_exists
        if not has_matrix_update and not has_valid_parity_impact_none(pr_body):
            if macos_hits:
                side_desc = "macOS client files without corresponding Windows client changes"
                hits = macos_hits
            else:
                side_desc = "Windows client files without corresponding macOS client changes"
                hits = windows_hits
            hit_lines = "\n".join(f"  - {p}" for p in hits)
            result.errors.append(
                f"Rule 2 (Bidirectional Mac <-> Windows Parity, Scheme A) failed: PR modifies {side_desc}.\n"
                f"Triggering file(s):\n{hit_lines}\n"
                "Mac and Windows are bidirectionally bound: align both platforms OR register the gap in "
                "`protocol/client-contract/parity_matrix.json`, or declare "
                "`Parity-Impact: none — <reason>` for pure platform-internal refactors:\n"
                "  Parity-Impact: none — <at least 10 chars explaining why the change is platform-internal>"
            )

    # Rule 3: parity_matrix.json Integrity Check (when file exists, or fail if deleted)
    if not matrix_exists:
        if PARITY_MATRIX_REL in norm_files:
            result.errors.append(
                f"Rule 3 (parity_matrix.json Integrity) failed: {PARITY_MATRIX_REL} was deleted or is missing on disk."
            )
        else:
            result.notes.append(f"Rule 3 skipped: {PARITY_MATRIX_REL} not found in repo root yet.")
    else:
        matrix_errors = validate_parity_matrix(repo_root)
        result.errors.extend(matrix_errors)

    return result


def _rev_exists(repo_root: Path, rev: str) -> bool:
    res = subprocess.run(
        ["git", "rev-parse", "--verify", rev],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def changed_paths_from_git(repo_root: Path, base: str | None = None, head: str | None = None) -> list[str]:
    base_cmd = ["git", "diff", "-z", "--no-renames", "--name-only"]
    if base is not None or head is not None:
        rev_base = base or "HEAD^1"
        rev_head = head or "HEAD"
        cmd = [*base_cmd, rev_base, rev_head]
    elif _rev_exists(repo_root, "HEAD^1") and _rev_exists(repo_root, "HEAD^2"):
        cmd = [*base_cmd, "HEAD^1", "HEAD"]
    else:
        base_ref = os.environ.get("GITHUB_BASE_REF", "").strip()
        if base_ref and _rev_exists(repo_root, f"origin/{base_ref}"):
            cmd = [*base_cmd, f"origin/{base_ref}...HEAD"]
        else:
            raise RuntimeError(
                "Unable to determine PR changed files from git (expected PR merge commit HEAD^1..HEAD "
                "or origin/$GITHUB_BASE_REF); pass --base/--head or --files."
            )

    diff = subprocess.run(
        cmd, cwd=repo_root, capture_output=True, text=True, encoding="utf-8", errors="surrogateescape"
    )
    if diff.returncode != 0:
        raise RuntimeError(f"git diff failed ({' '.join(cmd)}): {diff.stderr.strip()}")
    return [normalize_path(entry, strip_whitespace=False) for entry in diff.stdout.split("\0") if entry]


def _parse_explicit_files(
    file_args: list[str] | None,
    files_args: list[str] | None,
    files_from: Path | None,
) -> tuple[bool, list[str]]:
    provided = file_args is not None or files_args is not None or files_from is not None
    if not provided:
        return False, []

    collected: list[str] = []
    for item in file_args or []:
        norm = normalize_path(item)
        if norm:
            collected.append(norm)
    for blob in files_args or []:
        for token in re.split(r"[\r\n,]+", blob):
            norm = normalize_path(token)
            if norm:
                collected.append(norm)
    if files_from is not None:
        text = files_from.read_text(encoding="utf-8")
        for token in re.split(r"[\r\n,]+", text):
            norm = normalize_path(token)
            if norm:
                collected.append(norm)
    return True, collected


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Check contract sync and bidirectional Mac<->Windows parity.")
    ap.add_argument(
        "--event",
        default=os.environ.get("GITHUB_EVENT_NAME") or "local",
        help="Trigger event name (pull_request, push, workflow_dispatch, local).",
    )
    ap.add_argument(
        "--files",
        action="append",
        default=None,
        help="Comma- or newline-separated changed repo-relative paths (repeatable).",
    )
    ap.add_argument(
        "--file",
        action="append",
        default=None,
        help="Single changed repo-relative path (repeatable).",
    )
    ap.add_argument(
        "--files-from",
        type=Path,
        default=None,
        help="Path to a file listing changed repo-relative paths (comma or newline separated).",
    )
    ap.add_argument("--base", default=None, help="Git base revision (defaults to HEAD^1 on pull_request).")
    ap.add_argument("--head", default=None, help="Git head revision (defaults to HEAD on pull_request).")
    ap.add_argument(
        "--pr-body-file",
        type=Path,
        default=None,
        help="Read PR body from this UTF-8 file instead of the PR_BODY environment variable.",
    )
    ap.add_argument(
        "--repo-root",
        type=Path,
        default=ROOT,
        help="Repository root directory (defaults to repo root above scripts/ci/).",
    )
    args = ap.parse_args(argv)

    repo_root = args.repo_root.resolve()
    has_explicit_files, files = _parse_explicit_files(args.file, args.files, args.files_from)

    # Non-PR events without explicit file/revision overrides run static parity_matrix validation only.
    if args.event != "pull_request" and not has_explicit_files and args.base is None and args.head is None:
        matrix_path = repo_root / PARITY_MATRIX_REL
        if not matrix_path.is_file():
            print(f"contract-guard: event={args.event!r} (non-PR); {PARITY_MATRIX_REL} not present yet — ok")
            return 0
        matrix_errors = validate_parity_matrix(repo_root)
        if matrix_errors:
            for err in matrix_errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        print(f"contract-guard: event={args.event!r} (non-PR); {PARITY_MATRIX_REL} valid — ok")
        return 0

    if not has_explicit_files:
        try:
            files = changed_paths_from_git(repo_root, base=args.base, head=args.head)
        except RuntimeError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    if args.pr_body_file is not None:
        pr_body = args.pr_body_file.read_text(encoding="utf-8")
    else:
        pr_body = os.environ.get("PR_BODY", "")

    result = evaluate_guard(files=files, pr_body=pr_body, repo_root=repo_root)
    for note in result.notes:
        print(f"INFO: {note}")
    if result.errors:
        for err in result.errors:
            print(f"ERROR: {err}\n", file=sys.stderr)
        return 1

    print(f"contract-guard: checked {len(files)} changed file(s) (event={args.event!r}) — ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
