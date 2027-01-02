"""Three-tier progressive Skill Engine (L0 catalog -> L1 SKILL.md -> L2 templates/scripts).

Precedence (highest wins per `skill_id`):
1. Current matter private skills (`<matter_dir>/skills/<skill_id>/SKILL.md`, isolated per matter);
2. User custom skills (`~/.stardive/skills/<skill_id>/SKILL.md`);
3. Official builtin / cloud-synced skills (`engines/native/builtin_skills/<skill_id>/SKILL.md`).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from freefall.stardive.engines.native.protocol import LoadedSkill, SkillMeta

_SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_DEFAULT_BUILTIN_SKILLS_DIR = Path(__file__).resolve().parent / "builtin_skills"
_DEFAULT_USER_SKILLS_DIR = Path.home() / ".stardive" / "skills"


def _parse_frontmatter(raw: str) -> tuple[dict[str, str], str]:
    """Parse minimal YAML-style `---` frontmatter without external YAML dependencies."""
    text = raw.lstrip("\ufeff")
    if not text.startswith("---"):
        return {}, text.strip()
    lines = text.splitlines()
    end_idx = -1
    for i in range(1, min(len(lines), 40)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx < 0:
        return {}, text.strip()
    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        val = v.strip().strip('"').strip("'")
        if key:
            meta[key] = val
    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, body


def _parse_csv_tokens(raw: str) -> tuple[str, ...]:
    if not raw:
        return ()
    cleaned = raw.strip().strip("[]")
    parts = [p.strip().strip('"').strip("'") for p in re.split(r"[,，]+", cleaned)]
    return tuple(p for p in parts if p)


def _scan_dir(
    root: Path | None,
    source_layer: Literal["matter", "user", "builtin"],
) -> dict[str, SkillMeta]:
    found: dict[str, SkillMeta] = {}
    if root is None or not root.exists() or not root.is_dir():
        return found
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        skill_file = child / "SKILL.md"
        if not skill_file.is_file():
            continue
        try:
            raw = skill_file.read_text(encoding="utf-8")
        except OSError:
            continue
        fm, body = _parse_frontmatter(raw)
        skill_id = (fm.get("id") or fm.get("name") or child.name).strip().lower()
        if not _SKILL_ID_RE.fullmatch(skill_id):
            continue
        name = (fm.get("title") or fm.get("name") or skill_id).strip()[:48]
        desc = (fm.get("description") or (body.splitlines()[0] if body else "")).strip()[:120]
        found[skill_id] = SkillMeta(
            skill_id=skill_id,
            name=name,
            description=desc,
            source_layer=source_layer,
            root_dir=child.resolve(),
            task_kinds=_parse_csv_tokens(fm.get("task_kinds", "")),
            verify_hint=fm.get("verify_hint", "").strip()[:120],
        )
    return found


def _list_asset_paths(skill_root: Path, subdir: str) -> tuple[str, ...]:
    target = skill_root / subdir
    if not target.exists() or not target.is_dir():
        return ()
    out: list[str] = []
    for p in sorted(target.rglob("*")):
        if p.is_file() and not p.name.startswith("."):
            try:
                rel = p.relative_to(skill_root).as_posix()
                out.append(rel)
            except ValueError:
                continue
        if len(out) >= 24:
            break
    return tuple(out)


class SkillManager:
    """Discovers and progressively loads skills with strict matter > user > builtin precedence."""

    def __init__(
        self,
        *,
        builtin_dir: Path | None = None,
        user_dir: Path | None = None,
        matter_dir: Path | None = None,
    ) -> None:
        self.builtin_dir = _DEFAULT_BUILTIN_SKILLS_DIR if builtin_dir is None else builtin_dir
        self.user_dir = _DEFAULT_USER_SKILLS_DIR if user_dir is None else user_dir
        self.matter_dir = matter_dir

    def discover(self, *, matter_dir: Path | None = None) -> dict[str, SkillMeta]:
        """Return deduplicated skills keyed by `skill_id` with precedence matter > user > builtin."""
        eff_matter_dir = matter_dir if matter_dir is not None else self.matter_dir
        catalog: dict[str, SkillMeta] = {}
        catalog.update(_scan_dir(self.builtin_dir, "builtin"))
        catalog.update(_scan_dir(self.user_dir, "user"))
        if eff_matter_dir is not None:
            catalog.update(_scan_dir(eff_matter_dir / "skills", "matter"))
        return catalog

    def format_l0_catalog(
        self,
        *,
        matter_dir: Path | None = None,
        max_chars: int = 600,
    ) -> str:
        """Render an ultra-compact L0 skill index safe for the frozen system prompt prefix."""
        catalog = self.discover(matter_dir=matter_dir)
        if not catalog:
            return ""
        header = "可用按需技能目录（命中时调用 skill_load(skill_id) 获取完整工艺与自检清单）："
        lines = [header]
        used = len(header)
        for sid in sorted(catalog):
            meta = catalog[sid]
            entry = f"- {meta.skill_id}: {meta.description}"
            if used + 1 + len(entry) > max_chars:
                break
            lines.append(entry)
            used += 1 + len(entry)
        return "\n".join(lines) if len(lines) > 1 else ""

    def load_skill(
        self,
        skill_id: str,
        *,
        matter_dir: Path | None = None,
        max_chars: int = 8000,
    ) -> LoadedSkill | None:
        """Load L1 instructions and L2 template/script inventory on demand."""
        norm = (skill_id or "").strip().lower()
        if not _SKILL_ID_RE.fullmatch(norm):
            return None
        catalog = self.discover(matter_dir=matter_dir)
        meta = catalog.get(norm)
        if meta is None:
            return None
        skill_file = meta.root_dir / "SKILL.md"
        try:
            raw = skill_file.read_text(encoding="utf-8")
        except OSError:
            return None
        _, body = _parse_frontmatter(raw)
        return LoadedSkill(
            meta=meta,
            instructions_md=body[:max_chars],
            templates=_list_asset_paths(meta.root_dir, "templates"),
            scripts=_list_asset_paths(meta.root_dir, "scripts"),
        )
