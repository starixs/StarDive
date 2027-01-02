"""Evidence required to publish a slow-brain file delivery."""

from __future__ import annotations

import os
import re
import shutil
import stat
from collections.abc import Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from freefall.stardive.agent_os.conversation import ConversationCoordinator
from freefall.stardive.agent_os.models import ArtifactRecord, EvidenceState, TaskRecord
from freefall.stardive.engines.base import EngineTaskResult, same_task_run, sha256_file
from freefall.stardive.engines.document_evidence import document_structure_matches

_IGNORED = {".git", ".codex", "__pycache__", ".venv", "node_modules", "tmp", "temp", "scratch"}
_SCRIPTS = set(
    ".py .js .ts .jsx .tsx .sh .bash .zsh .ps1 .bat .cmd .sql .swift .rs .c .cpp .cs .go .java .kt .rb .lua .r .php".split()
)
_TABLE = "表格"
_REPORT = "报告文件|文档"
_FORMATS = {
    r"pptx?|幻灯片|演示文稿": {".pptx"},
    r"pdf": {".pdf"},
    r"word|docx": {".docx"},
    r"excel|xlsx": {".xlsx"},
    r"csv": {".csv"},
    r"html|网页": {".html", ".htm"},
    r"markdown": {".md", ".markdown"},
    r"脚本|代码|程序": _SCRIPTS,
    _TABLE: {".xlsx", ".csv"},
    _REPORT: {".docx", ".pdf"},
}
_KNOWN_OUTPUTS = set().union(*_FORMATS.values(), {".txt", ".json", ".xml", ".zip", ".png", ".jpg", ".svg", ".css"})
_DOCUMENTS = set().union(*_FORMATS.values()) - _SCRIPTS
_INTERMEDIATES = {".md", ".markdown", ".htm", ".html"}
_AUXILIARY = re.compile(
    r"草稿|初稿|临时|中间稿|来源|原稿|素材|辅助|大纲|提纲|"
    r"(?:^|[._ -])(?:drafts?|tmp|temp|helpers?|sources?|inputs?|outline|notes|preview)(?:$|[._ 0-9-])",
    re.I,
)
_CHINESE_COUNTS = {word: number for number, word in enumerate("一二三四五六七八九十", 1)}
_EDIT = r"修改|更新|改成|改为|调整|改写|重写|完善|改一下|重做|精简|润色|加一页|删一页"
_PAGE = re.compile(r"第\s*[0-9一二三四五六七八九十百]+\s*页")
_SEPARATE_FILE = re.compile(r"另存|副本|导出|保存为|生成|制作|新建|输出|(?<!重)做[一两二三0-9]?[份个张]|表格文件")
_OUTPUT_VERB = re.compile(rf"导出|另存|转换|转成|转为|保存为|制作|生成|编写|输出|{_EDIT}|做|写")
_NEGATIVE = re.compile(r"(?:不要|不需要|无需|不用|别再|不必)[^，,。；;\n]*")
_REFERENCE = r"(?:基于|根据|依据|按照|参照|参考)"
_SOURCE = re.compile(_REFERENCE + r"[^，,。；;\n]*")
_QUOTED = re.compile(r"""["'“‘「《]([^"'”’」》\n]+)["'”’」》]""")
_NAME_TOKEN = re.compile(r"\x00(\d+)\x00")
_BARE_DOCUMENT = re.compile(
    r"""[^\n、，,。；;：:\x00"'“”‘’「」《》]{1,255}?(?:"""
    + "|".join(map(re.escape, sorted(_DOCUMENTS)))
    + r")(?![a-z0-9_.])"
)
_EDIT_PREFIX = re.compile(
    rf"^\s*(?:(?:请|麻烦)?(?:帮我)?(?:用\s*codex\s*)?(?:把|将|编辑|{_EDIT})(?:的是|一下)?"
    r"|(?:原件|原文件|目标|对象|文件|文档)(?:是|为))\s*"
)
_EDIT_OUTPUT = re.compile(
    _SEPARATE_FILE.pattern
    + r"|转换|转成|转为|命名为|(?<!原)文件名(?:为|是|[：:])"
    + rf"|(?<=\x00)\s*改[成为](?=\s*(?:\x00|{'|'.join(_FORMATS)}))"
)
_FIELD = r"(?:标题|正文|内容|文字|文本)\s*"
_REPLACEMENT = r"(?:修改|改|改写|更新|设置|替换)?(?:为|成|是|[：:])\s*"
_CONTENT_NAMES = re.compile(rf"({_FIELD})(?:\x00\d+\x00\s*)?({_REPLACEMENT})\x00\d+\x00")
_QUANTITY = (
    r"(?<![第0-9两一二三四五六七八九十百千])([0-9]+|[两一二三四五六七八九十百千几多若干]+)"
    r"\s*(?:份|个(?!\s*(?:工作表|表单|季度|月|页|图|数据|字段)))"
)
_BEFORE = re.compile(_QUANTITY + r"[^，,、和与及。；;\n]{0,20}$")
_AFTER = re.compile(r"(?:(?:文件|[两二三四五六七八九十2-9]种格式)\s*)?(?:[，,]\s*)?(各\s*)?" + _QUANTITY)
_EACH = re.compile(r"各\s*" + _QUANTITY)
_JOIN = re.compile(r"\s*(?:[，,、和与及+＋]|以及)\s*")


def _edit_documents(text: str, saved: list[str]) -> tuple[str, set[str], bool]:
    """Separate original document names from replacement text and any later output clause."""
    if "." not in text and not saved:
        return text, set(), False
    if not re.search(_EDIT + r"|编辑", text) and not (_PAGE.search(text) and re.search(r"改|删|加", text)):
        return text, set(), False

    def bare(match: re.Match[str]) -> str:
        # Preserve spaces in the stem. Never take just the final word as a filename.
        value = match[0]
        prefix = re.search(_FIELD + _REPLACEMENT, value) or _EDIT_PREFIX.match(value)
        if not prefix and (_EDIT_OUTPUT.search(value) or _SOURCE.search(value)):
            return value
        offset = prefix.end() if prefix else 0
        saved.append(value[offset:].strip())
        return value[:offset] + f"\x00{len(saved) - 1}\x00"

    masked = _CONTENT_NAMES.sub(r"\1\2 ", _BARE_DOCUMENT.sub(bare, text))
    separate = _EDIT_OUTPUT.search(masked)
    body = masked[: separate.start()] if separate else masked
    originals = {
        saved[int(m[1])]
        for m in _NAME_TOKEN.finditer(body)
        if Path(saved[int(m[1])]).suffix in _DOCUMENTS and not re.search(_REFERENCE + r"\s*$", body[: m.start()])
    }
    if separate:
        if not originals:
            return text, set(), False
        # The original is an input to the export, not another expected output.
        output = re.sub(r"^(?:另存|导出|保存|转换|转|改)(?:成|为)", "输出 ", masked[separate.start() :].lstrip())
        return output, originals, True
    if originals:
        body = re.sub(r"((?:中|里)的)表格", r"\1", body)
    return body, originals, False


def _mentions(clause: str) -> list[tuple[int, int, str]]:
    mentions = sorted(
        (m.start(), m.end(), pattern)
        for pattern in _FORMATS
        for m in re.finditer(rf"(?<![a-z])(?:{pattern})(?![a-z])", clause)
    )
    # "Excel 表格" and "Word 文档" specify one precise format, never two files
    # or a choice to substitute a CSV for an explicitly requested workbook.
    result: list[tuple[int, int, str]] = []
    for start, end, pattern in mentions:
        if result:
            left, right, prior = result[-1]
            gap = clause[right:start].strip()
            if pattern in (_TABLE, _REPORT) and re.fullmatch(r"[^，,、和与及。；;份个]{0,16}", gap):
                result[-1] = left, end, prior
                continue
            if prior in (_TABLE, _REPORT) and re.fullmatch(r"[，,]?\s*(?:格式(?:为|是)|用|为|是)?", gap):
                result[-1] = left, end, pattern
                continue
        result.append((start, end, pattern))
    return result


def _number(raw: str) -> int:
    return int(raw) if raw.isdecimal() and len(raw) <= 9 else _CHINESE_COUNTS.get(raw.replace("两", "二"), 0)


def _quantities(output: str, names: set[str]) -> list[tuple[set[str], int]] | None:
    """Bind quantities inside one output clause. An unresolved or conflicting count vetoes the batch."""
    counts: dict[str, int] = {}
    explicit = set()
    for clause in output.splitlines():
        mentions = _mentions(clause)
        if not mentions:
            # A quantity attached solely to a list of filenames must agree
            # with that list. The names themselves have already been masked.
            named_files = _NAME_TOKEN.findall(clause)
            numbers = re.findall(_QUANTITY, clause)
            if _EACH.search(clause) or (named_files and numbers and sum(map(_number, numbers)) != len(named_files)):
                return None
            continue
        quantities: list[set[int]] = [set() for _ in mentions]
        group_start = 0
        for i in range(len(mentions) + 1):
            # Examine each gap once. In "PPT，2份 PDF" the comma binds the
            # count to PDF. With no separator we cannot safely pick a side.
            left = mentions[i - 1][1] if i else 0
            right = mentions[i][0] if i < len(mentions) else len(clause)
            gap = clause[left:right].strip()
            prefix = _BEFORE.search(gap) if i < len(mentions) else None
            suffix = _AFTER.match(gap) if i else None
            if prefix and suffix and prefix.start() < suffix.end():
                if not gap.startswith(("，", ",")):
                    return None
                suffix = None
            if prefix:
                quantities[i].add(_number(prefix[1]))
            if suffix:
                if suffix[1] and group_start == i - 1:
                    return None
                for j in range(group_start if suffix[1] else i - 1, i):
                    quantities[j].add(_number(suffix[2]))
            if _EACH.search(gap, suffix.end() if suffix else 0):
                return None
            if not _JOIN.fullmatch(gap):
                group_start = i
        local: dict[str, int] = {}
        for (_, _, pattern), values in zip(mentions, quantities, strict=True):
            if len(values) > 1 or 0 in values:
                return None
            if values:
                explicit.add(pattern)
                local[pattern] = local.get(pattern, 0) + next(iter(values))
            else:
                local.setdefault(pattern, 0)
        for pattern, n in local.items():
            counts[pattern] = counts.get(pattern, 0) + max(n, 1)

    groups: list[tuple[set[str], int]] = []
    for pattern, allowed in _FORMATS.items():
        named = sum(Path(name).suffix in allowed for name in names)
        if pattern not in counts and (
            pattern in (_TABLE, _REPORT)
            or any(generic in counts and allowed <= _FORMATS[generic] for generic in (_TABLE, _REPORT))
        ):
            continue
        if named and pattern in explicit and named != counts[pattern]:
            return None
        if pattern in counts or named:
            # Ambiguous overlapping requirements cannot share the same file.
            if any(other & allowed for other, _ in groups):
                return None
            groups.append((allowed, max(named, counts.get(pattern, 0))))
    return groups


@dataclass(frozen=True)
class _Targets:
    names: set[str]
    groups: list[tuple[set[str], int]]
    excluded: set[str]
    sources: set[str]
    valid: bool
    edit: bool
    blank_template: bool

    @classmethod
    def parse(cls, goal: str) -> _Targets:
        # Protect filenames before looking for verbs, format words or numbers
        # inside them. Keep barriers where source and negative clauses used to be.
        saved: list[str] = []

        def protect(match: re.Match[str]) -> str:
            name = match[1] if match.lastindex else match[0]
            if Path(name).suffix not in _KNOWN_OUTPUTS:
                return match[0]
            saved.append(name)
            return f"\x00{len(saved) - 1}\x00"

        def filenames(text: str) -> set[str]:
            return {Path(saved[int(m[1])]).name for m in _NAME_TOKEN.finditer(text)}

        text = _QUOTED.sub(protect, goal.lower().replace("\x00", ""))
        positive, originals, separate_output = _edit_documents(_NEGATIVE.sub("\n", text), saved)
        page = _PAGE.search(positive)
        page_edit = bool(page and re.search(r"改|调整|精简|重写|更新|删|加", positive))
        new_document = page and re.search(r"(?:新建|制作|生成)\s*(?:一|1)?份", positive[: page.start()])
        if page and page_edit:
            # "改成表格" describes page content up to the next output
            # instruction. Keep e.g. "另存为 PDF" and its quantities intact.
            separate = _SEPARATE_FILE.search(positive, page.end())
            end = separate.start() if separate else len(positive)
            body = positive[page.start() : end].replace(_TABLE, "")
            prefix = re.sub(r"《[^《》\n]+》", "", positive[: page.start()])
            positive = prefix + body + positive[end:]
        clauses = _OUTPUT_VERB.split(positive)
        inputs = [clauses[0]] if len(clauses) > 1 else []
        outputs = clauses[1:] or clauses
        inputs.extend(source for c in outputs for source in _SOURCE.findall(c))
        tokens = re.compile(r"[^\s、，,。；;和与及\x00]+")
        source_text = re.sub(_REFERENCE + r"|把|将", " ", "\n".join(inputs))
        sources = filenames(tokens.sub(protect, source_text))
        output = "\n".join(_SOURCE.sub("\n", c) for c in outputs)
        output = tokens.sub(protect, output)
        names = filenames(output)
        if separate_output:
            sources.update(Path(name).name for name in originals)
        else:
            sources.difference_update(originals)
            names.update(originals)
        groups = _quantities(output, names)
        negative = "\n".join(_NEGATIVE.findall(text))
        excluded = {ext for _, _, pattern in _mentions(negative) for ext in _FORMATS[pattern]}
        sources.update(filenames(negative))
        edit = bool(originals and not separate_output) or (
            not separate_output
            and not (groups or names)
            and bool(re.search(_EDIT, positive) or _PAGE.search(positive))
            and not re.search(r"另存|副本|导出", positive)
            and not new_document
            and (page_edit or "原样" not in positive)
        )
        blank = bool(re.search(r"空白(?:的)?(?:模板|表格|工作簿|工作表|excel)", output))
        return cls(names, groups or [], excluded, sources, groups is not None, edit, blank)

    def includes(self, path: Path) -> bool:
        if path.name.lower() in self.names:
            return True
        return any(path.suffix.lower() in allowed for allowed, _ in self.groups)

    def matches(self, files: set[Path]) -> bool:
        names = [p.name.lower() for p in files]
        if not self.valid or not files or any(names.count(name) != 1 for name in self.names):
            return False
        for path in files:
            suffix = path.suffix.lower()
            if suffix not in _KNOWN_OUTPUTS or suffix in self.excluded or path.name.lower() in self.sources:
                return False
            if (self.names or self.groups) and not self.includes(path):
                return False
        return all(sum(p.suffix.lower() in allowed for p in files) == count for allowed, count in self.groups)

    def discover(self, claimed: set[Path], changed: set[Path], command_succeeded: bool) -> set[Path]:
        # Explicit names and current-turn declarations can disambiguate a
        # changed file. Never choose arbitrarily between equivalent candidates.
        selected = set(claimed)
        for name in self.names:
            if not any(p.name.lower() == name for p in selected):
                selected.update(p for p in changed if p.name.lower() == name)
        if command_succeeded:
            for allowed, count in self.groups:
                if sum(p.suffix.lower() in allowed for p in selected) < count:
                    selected.update(p for p in changed if p.suffix.lower() in allowed)
        return selected if self.matches(selected) else set()


def _workspace_path(workdir: Path, name: str, *, missing_ok: bool = False) -> Path | None:
    """Normalize parent aliases only. Never traverse a link in the workspace."""
    if not isinstance(name, str) or not name.strip() or workdir.is_symlink():
        return None
    try:
        root = workdir.resolve(strict=True)
        path = workdir / name
        relative = path.relative_to(workdir if path.is_relative_to(workdir) else root)
        if not relative.parts or _ignored(relative):
            return None
        path = root
        for part in relative.parts:
            path /= part
            if path.is_symlink():
                return None
        try:
            info = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            return path if missing_ok else None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve(strict=True) != path:
            return None
    except (ValueError, OSError, RuntimeError):
        return None
    return path


def _ignored(relative: Path) -> bool:
    return any(part.startswith((".", "~")) or part.lower() in _IGNORED for part in relative.parts) or bool(
        re.search(r"\.(?:tmp|temp|part)\.", relative.name, re.I)
    )


def _stamp(st: os.stat_result) -> tuple[int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size


def _snapshot_failed(exc: OSError) -> None:
    # An incomplete initial scan could make a pre-existing output look new.
    raise exc


def snapshot_workdir(workdir: Path) -> dict[Path, tuple[int, int, int, int]]:
    files = {}
    if workdir.is_symlink():
        raise ValueError("invalid workspace")
    canonical = workdir.resolve(strict=True)
    for root, dirs, names in os.walk(canonical, onerror=_snapshot_failed):
        dirs[:] = [d for d in dirs if not _ignored(Path(d)) and not (Path(root) / d).is_symlink()]
        for name in names:
            if _ignored(Path(name)):
                continue
            path = Path(root) / name
            st = path.stat(follow_symlinks=False)
            if stat.S_ISREG(st.st_mode):
                files[path] = _stamp(st)
    return files


def requires_original(goal: str) -> bool:
    """Only an in-place edit without an explicit output needs a prior document."""
    return _Targets.parse(goal).edit


def original_is_unambiguous(goal: str, target: ArtifactRecord, artifacts: Sequence[ArtifactRecord]) -> bool:
    """The generic resolver's most-recent fallback is insufficient permission to edit a file."""
    if target not in artifacts:
        return False
    text = goal.lower()
    targets = _Targets.parse(goal)
    if targets.edit and targets.names:
        name = Path(target.location).name.lower()
        if targets.names != {name} or not targets.matches({Path(target.location)}):
            return False
        if Path(target.title).suffix.lower() in _DOCUMENTS and target.title.lower() != name:
            return False
        if [a for a in artifacts if name in (Path(a.location).name.lower(), a.title.lower())] != [target]:
            return False
    # A named document must match exactly. Quoted replacement text such
    # as a new page heading is content, not the identity of the document.
    for mention in _QUOTED.finditer(text):
        before, after = text[: mention.start()].rstrip(), text[mention.end() :].lstrip(" 的")
        if _PAGE.match(after) or re.search(
            r"(?:改|编辑|更新|调整|精简|重写)(?:的是|一下)?$|(?:文档|原件|文件|目标|对象)(?:是|为)?$", before
        ):
            if mention[1].strip() not in (target.title.lower(), Path(target.location).stem.lower(), *targets.names):
                return False
    if targets.edit and targets.names:
        return True
    # A filename left only in quoted content is not a way to disambiguate two prior documents.
    text = _QUOTED.sub(lambda m: "" if Path(m[1]).suffix in _DOCUMENTS else m[0], text)
    named = [a for a in artifacts if a.ref.lower() in text or (a.title and a.title.lower() in text)]
    if named:
        return named == [target]
    paged = _PAGE.search(goal)
    return [a for a in artifacts if a.location and (not paged or "pages" in a.capabilities)] == [target]


def _edit_path(task: TaskRecord, workdir: Path, target: ArtifactRecord | None) -> Path | None:
    if (
        target is None
        or not task.matter_id
        or target.verification_status != "verified"
        or target.matter_id != task.matter_id
        or target.task_id != task.task_id
        or target.privacy_epoch != task.privacy_epoch
        or not target.artifact_id
        or target.version <= 0
        or not re.fullmatch(r"[0-9a-f]{64}", target.content_hash)
    ):
        return None
    # A stale or differently named version cannot fall through to the most
    # recent item just because its title or reference is a substring.
    refs = re.findall(r"[a-z0-9_-]+@[0-9]+", task.goal, re.I)
    if any(ref.lower() != target.ref.lower() for ref in refs):
        return None
    path = _workspace_path(workdir, target.location)
    if (
        path is None
        or path.suffix.lower() not in _DOCUMENTS
        or not _Targets.parse(task.goal).matches({path})
        or not _Targets.parse(target.artifact_type).matches({path})
        or (_PAGE.search(task.goal) and "pages" not in target.capabilities)
    ):
        return None
    return path


def original_matches(task: TaskRecord, workdir: Path, target: ArtifactRecord | None) -> bool:
    """Check the named original on a worker, without scanning or guessing workspace files."""
    path = _edit_path(task, workdir, target)
    if path is None or target is None:
        return False
    try:
        before = _stamp(path.stat())
        return (
            sha256_file(path) == target.content_hash
            and _workspace_path(workdir, target.location) == path
            and _stamp(path.stat()) == before
        )
    except OSError:
        return False


def prepare_delivery(
    task: TaskRecord,
    workdir: Path,
    changed: dict[Path, tuple[int, int, int, int]],
    declarations: list[dict[str, Any]],
    command_succeeded: bool,
    *,
    existing: Collection[Path] = (),
    target: ArtifactRecord | None = None,
) -> dict[Path, dict[str, Any]] | None:
    """Select and verify the complete batch in a worker, without writing to SQLite."""
    targets = _Targets.parse(task.goal)
    if not targets.valid:
        return None
    bound = None
    if targets.edit:
        # A context-free edit cannot borrow the only changed file. Use the
        # verified version selected before the turn, including its exact path.
        bound = _edit_path(task, workdir, target)
        if bound is None or bound not in existing:
            return None if declarations or target else {}
        targets = replace(targets, names={bound.name.lower()}, groups=[({bound.suffix.lower()}, 1)])
    claims: dict[Path, dict[str, Any]] = {}
    ids: dict[str, Path] = {}
    for item in declarations:
        name = item.get("path")
        if not isinstance(name, str) or not name.strip():
            return None
        if any(item.get(key, getattr(task, key)) != getattr(task, key) for key in ("task_id", "run_id", "matter_id")):
            return None
        candidate = Path(name)
        if item.get("type") == "fileChange" and not targets.includes(candidate):
            # HTML and Markdown can be disposable inputs to a conversion.
            # Never ignore a requested file, an explicit delivery claim or
            # an unowned change, even when a command produced a valid output.
            suffix = candidate.suffix.lower()
            if targets.groups or targets.names:
                if suffix in _INTERMEDIATES:
                    draft = _workspace_path(workdir, name, missing_ok=True)
                    if draft is None or (draft in existing and (item.get("deleted") or draft not in changed)):
                        return None
                    continue
                if suffix not in _DOCUMENTS:
                    continue
            elif suffix in _SCRIPTS:
                continue
        path = _workspace_path(workdir, name)
        if path is None or path not in changed or item.get("deleted"):
            return None
        if item.get("type") == "fileChange" and (targets.groups or targets.names) and not targets.includes(path):
            continue
        if not _Targets.parse(str(item.get("artifact_type") or "")).matches({path}):
            return None
        aid = item.get("artifact_id")
        if aid is not None and (
            not isinstance(aid, str) or not aid or aid != aid.strip() or ids.setdefault(aid, path) != path
        ):
            return None
        previous = claims.get(path, {})
        for key in ("artifact_id", "content_hash", "derived_from"):
            if key in previous and key in item and previous[key] != item[key]:
                return None
        claims[path] = {**previous, **item}
        if previous.get("type") == "artifactDelivered":
            claims[path]["type"] = "artifactDelivered"

    if bound is not None and not command_succeeded and bound not in claims:
        return None if claims else {}
    selected = targets.discover(set(claims), set(changed), command_succeeded)
    if not selected:
        # An empty selection permits a substantive outline only when there
        # was no conflicting delivery claim, including after helper cleanup.
        return None if claims else {}
    for path in sorted(selected - claims.keys()):
        claims[path] = {}

    if bound is not None and target is not None:
        if selected != {bound}:
            return None
        item = claims[bound]
        if (
            item.get("artifact_id", target.artifact_id) != target.artifact_id
            or item.get("derived_from", target.ref) != target.ref
        ):
            return None
        item.update(artifact_id=target.artifact_id, derived_from=target.ref, artifact_type=target.artifact_type)
        item.setdefault("title", target.title)

    root = workdir.resolve(strict=True)
    generic_report = any(allowed == _FORMATS[_REPORT] for allowed, _ in targets.groups)
    generic_table = any(allowed == _FORMATS[_TABLE] for allowed, _ in targets.groups)
    for path, item in claims.items():
        if path.name.lower() not in targets.names:
            relative = path.relative_to(root)
            if path.suffix.lower() in _DOCUMENTS and any(_AUXILIARY.search(part) for part in relative.parts):
                return None
            if item.get("type") != "artifactDelivered":
                if generic_report and path.suffix.lower() in _FORMATS[_REPORT]:
                    reports = {p for p in changed if p.suffix.lower() in _FORMATS[_REPORT]}
                    if not command_succeeded or path in existing or reports != {path}:
                        return None
                if generic_table and path.suffix.lower() in _FORMATS[_TABLE] and path in existing:
                    return None
        if (
            _workspace_path(workdir, str(path)) != path
            or not changed[path][-1]
            or _stamp(path.stat()) != changed[path]
            or not document_structure_matches(path, blank_template=targets.blank_template)
        ):
            return None
        digest = sha256_file(path)
        if bound is not None and target is not None and digest == target.content_hash:
            return None
        if _stamp(path.stat()) != changed[path] or item.get("content_hash", digest) != digest:
            return None
        item["content_hash"] = digest
    return claims


def register_delivery(
    coord: ConversationCoordinator,
    task: TaskRecord,
    claims: dict[Path, dict[str, Any]],
    registered: list[ArtifactRecord],
    *,
    target: ArtifactRecord | None = None,
) -> None:
    """Recheck ownership inside the batch transaction before creating each version."""
    edit = _Targets.parse(task.goal).edit
    for path, item in claims.items():
        if aid := item.get("artifact_id"):
            previous = coord.store.get_artifact(aid)
            if previous and (previous.matter_id != task.matter_id or previous.task_id != task.task_id):
                raise ValueError("foreign artifact")
            if edit and (previous is None or previous != target or previous.location != str(path)):
                raise ValueError("edit target changed")
        if origin := item.get("derived_from"):
            source = coord.store.get_artifact_by_ref(origin)
            if source is None or source.matter_id != task.matter_id:
                raise ValueError("foreign artifact source")
        artifact = coord.register_artifact(
            artifact_id=item.get("artifact_id"),
            matter_id=task.matter_id,
            task_id=task.task_id,
            run_id=task.run_id,
            artifact_type=str(item.get("artifact_type") or path.suffix.lstrip(".")),
            title=str(item.get("title") or path.stem),
            location=str(path),
            content_hash=item["content_hash"],
            derived_from=str(item.get("derived_from") or ""),
            verification_status="verified",
            summary=str(item.get("summary") or ""),
            expected_privacy_epoch=task.privacy_epoch,
        )
        if artifact is None:
            raise ValueError("artifact registration declined")
        registered.append(artifact)


def delivery_result(
    task: TaskRecord, result: EngineTaskResult, workdir: Path, coord: ConversationCoordinator
) -> EngineTaskResult:
    """Fail closed at the engine boundary even when a provider returns conflicting evidence."""
    unknown = EngineTaskResult(task.task_id, task.run_id, "", "unknown")
    if not isinstance(result, EngineTaskResult) or result.task_id != task.task_id or result.run_id != task.run_id:
        return unknown
    if type(result.changed_files) is int and result.changed_files > 0:
        unknown = replace(unknown, changed_files=result.changed_files)
    if result.evidence_state == EvidenceState.DENIED or result.status == "denied":
        return replace(unknown, status="denied", evidence_state=EvidenceState.DENIED)
    if result.status in ("failed", "timeout", "interrupted", "cancelled"):
        return replace(unknown, status="interrupted" if result.status == "cancelled" else result.status)
    if (
        result.status != "completed"
        or result.evidence_state != EvidenceState.VERIFIED
        or not result.thread_id
        or result.error
        or not (result.artifacts or result.desktop_verified is True)
    ):
        return unknown
    # Native runs already hashed these files, after the client closed. Bind the
    # returned records back to that exact run without reading large files twice.
    run = coord.store.get_engine_run(task.run_id)
    if not (
        run
        and run.engine_kind == task.engine_kind
        and run.status == "completed"
        and not run.revoked
        and run.thread_id == result.thread_id
        and run.task_id == task.task_id
        and run.matter_id == task.matter_id
        and run.privacy_epoch == task.privacy_epoch
        and run.transcript
        and run.transcript[-1].get("event") == "turn_finished"
        and run.transcript[-1].get("status") == "completed"
        and all(isinstance(a, ArtifactRecord) for a in result.artifacts)
        and run.transcript[-1].get("artifacts") == [a.ref for a in result.artifacts]
    ):
        return unknown
    # Match the exact event range published in the same write transaction.
    # A reused task ID, a newer run or a clock adjustment cannot transfer ownership.
    after = run.transcript[-1].get("registered_after")
    stamps = run.transcript[-1].get("file_stamps")
    current = coord.store.get_task(task.task_id)
    if (
        current is None
        or not same_task_run(current, task)
        or current.status != "completed"
        or current.engine_thread_id != result.thread_id
        or current.evidence_state != EvidenceState.VERIFIED
    ):
        return unknown
    from freefall.stardive.engines.codex import is_codex_desktop_only

    desktop = is_codex_desktop_only(task.goal)
    if desktop or result.desktop_verified or not result.artifacts:
        # The bridge may also have been available to a file task. Its presence,
        # progress messages or an observation do not prove a requested delivery.
        if (
            result.desktop_verified is True
            and not result.artifacts
            and run.transcript[-1].get("desktop_verified") is True
            and task.engine_kind == "codex"
            and current.goal == task.goal
            and desktop
            and type(result.changed_files) is int
            and result.changed_files == 0
            and type(run.transcript[-1].get("changed_files")) is int
            and run.transcript[-1]["changed_files"] == 0
        ):
            return result
        return unknown
    if type(after) is not int or not isinstance(stamps, list) or len(stamps) != len(result.artifacts):
        return unknown
    events = coord.store.list_events(after_seq=after, kinds=("artifact_registered",), limit=len(result.artifacts))
    if len(events) != len(result.artifacts):
        return unknown
    targets = _Targets.parse(task.goal)
    if targets.edit:
        if len(result.artifacts) != 1:
            return unknown
        artifact = result.artifacts[0]
        previous = coord.store.get_artifact_by_ref(artifact.derived_from)
        if (
            previous is None
            or previous.artifact_id != artifact.artifact_id
            or previous.version + 1 != artifact.version
            or previous.task_id != task.task_id
            or previous.matter_id != task.matter_id
            or previous.privacy_epoch != task.privacy_epoch
            or previous.verification_status != "verified"
            or previous.location != artifact.location
            or previous.artifact_type != artifact.artifact_type
            or previous.content_hash == artifact.content_hash
        ):
            return unknown
    files = set()
    for event, artifact, stamp in zip(events, result.artifacts, stamps, strict=True):
        if (
            artifact.task_id != task.task_id
            or artifact.matter_id != task.matter_id
            or artifact.privacy_epoch != task.privacy_epoch
            or event.task_id != task.task_id
            or event.matter_id != task.matter_id
            or event.privacy_epoch != task.privacy_epoch
            or event.payload.get("run_id") != task.run_id
            or event.payload.get("ref") != artifact.ref
            or event.payload.get("version") != artifact.version
            or event.payload.get("artifact_id") != artifact.artifact_id
            or event.payload.get("derived_from") != artifact.derived_from
            or not re.fullmatch(r"[0-9a-f]{64}", artifact.content_hash)
            or artifact.verification_status != "verified"
            or coord.store.get_artifact(artifact.artifact_id) != artifact
        ):
            return unknown
        path = _workspace_path(workdir, artifact.location)
        try:
            if path is None or list(_stamp(path.stat())) != stamp:
                return unknown
        except OSError:
            return unknown
        files.add(path)
    return result if len(files) == len(result.artifacts) and targets.matches(files) else unknown


def stage_visible_copies(artifacts: Sequence[ArtifactRecord], workdir: Path, staging: Path) -> list[tuple[Path, str]]:
    """Copy into the destination filesystem and verify bytes before exposing any final name."""
    files = []
    for index, artifact in enumerate(artifacts):
        source = _workspace_path(workdir, artifact.location)
        if source is None:
            raise ValueError("invalid delivery source")
        tmp = staging / str(index)
        with source.open("rb") as src, tmp.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        if sha256_file(tmp) != artifact.content_hash:
            raise ValueError("delivery content changed")
        shutil.copymode(source, tmp)
        files.append((tmp, source.name))
    return files


def publish_visible_copies(staged: list[tuple[Path, str]], target: Path) -> list[Path]:
    """A hard link publishes a complete file exclusively, including across competing copies."""
    published: list[tuple[Path, Path]] = []
    try:
        for tmp, name in staged:
            dest = target / name
            index = 2
            while True:
                try:
                    dest.hardlink_to(tmp)
                    break
                except FileExistsError:
                    dest = target / f"{Path(name).stem}_{index}{Path(name).suffix}"
                    index += 1
            published.append((tmp, dest))
        return [dest for _, dest in published]
    except BaseException:
        for tmp, dest in published:
            with suppress(OSError):
                if os.path.samestat(tmp.stat(), dest.stat(follow_symlinks=False)):
                    dest.unlink()
        raise
