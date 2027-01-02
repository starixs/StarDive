"""One displayed question. No dialogue history, audio, or confirmation tokens."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING
from weakref import ReferenceType, ref

from freefall.stardive.intent import has_desktop_action_intent, is_readonly_intent, is_self_quit_intent

if TYPE_CHECKING:
    from freefall.stardive.context import PrimaryGoal

CHOICE_TTL_S = 120.0
RESTATE_TARGET = "请重新说明任务和操作对象。"

# Remove at most one selection prefix and one particle. The remainder has to be
# a complete label or ordinal, never a substring of a longer instruction.
_SELECT = re.compile(r"(?:(?:请|麻烦你?)?(?:我|帮我)?就?选择?|我?就|(?:i |please )?(?:choose|pick) )\s*")
_NEW_REQUEST = re.compile(
    r"(?:(?:请你?|麻烦你?)?[，, ]*(?:帮我|替我)?(?:搜索|查询|查找|总结|整理|创建|写一|换个问题)|"
    r"(?:please )?(?:search|find|look up|summarize|create|write|what|how|why|where)\b)"
)


def _normalized(label: str) -> str:
    return " ".join(label.split()).casefold().strip(" ，。！？,.!?…")


def _forms(text: str) -> set[str]:
    words = _normalized(text)
    forms = {words}
    if prefix := _SELECT.match(words):
        forms.add(words[prefix.end() :])
    forms.update(word[:-1].rstrip() for word in tuple(forms) if word.endswith(("吧", "啊", "呀")))
    forms.discard("")
    return forms


def _ordinal(text: str) -> int | None:
    if match := re.fullmatch(r"第?([一二三四五六七八九]|[0-9]{1,2})[个项]?", text):
        number = match[1]
        return int(number) if number.isdecimal() else "一二三四五六七八九".index(number) + 1
    if match := re.fullmatch(r"(?:the )?(first|second|third|fourth)(?: one)?", text):
        return ("first", "second", "third", "fourth").index(match[1]) + 1
    return None


def option_ids(options: Sequence[str]) -> tuple[int, ...]:
    # Process-local fingerprints let us reject stale replies without retaining
    # the old labels. A matching hash alone can never authorize continuation.
    return tuple(hash(_normalized(label)) for label in options)


def is_choice_reply(text: str, ids: tuple[int, ...], *, ordinals: bool = True) -> bool:
    return bool(ids) and any(
        hash(word) in ids or (ordinals and 1 <= (_ordinal(word) or 0) <= len(ids)) for word in _forms(text)
    )


def matches_option(text: str, options: Sequence[str]) -> bool:
    """A literal, its spoken form and any ordinal must all identify one slot."""
    if not options:
        return False
    labels = [_normalized(label) for label in options]
    if not all(labels) or len(set(labels)) != len(labels):
        return False
    forms = _forms(text)
    slots = {i for i, label in enumerate(labels, 1) if label in forms}
    slots.update(n for word in forms if (n := _ordinal(word)) is not None)
    return len(slots) == 1 and 1 <= slots.pop() <= len(labels)


def named_focus(state: dict) -> bool:
    """A receipt alone can never fill a gap in a client focus report."""
    app = state.get("frontmost_app")
    focus = state.get("ax_focus")
    if not isinstance(focus, dict) or focus.keys() - {"role", "title", "context", "after_cmd"}:
        return False
    required = (state.get("frontmost_bundle"), focus.get("role"), focus.get("title"))
    return (
        all(isinstance(value, str) and value.strip() for value in required)
        and (app is None or (isinstance(app, str) and bool(app.strip())))
        and all(isinstance(focus[key], str) and focus[key].strip() for key in ("context", "after_cmd") if key in focus)
    )


def independent_instruction(text: str) -> bool:
    words = _normalized(text)
    return bool(
        words
        and not _SELECT.match(words)
        and (
            _NEW_REQUEST.match(words)
            or has_desktop_action_intent(words)
            or is_readonly_intent(words)
            or is_self_quit_intent(words)
        )
    )


def focus_identity(state: dict) -> tuple:
    """Ignore receipt metadata only when the app and named field can still be compared."""
    bundle = state.get("frontmost_bundle")
    focus = state.get("ax_focus")
    if isinstance(focus, dict):
        named = named_focus(state)
        focus = tuple(sorted((key, value) for key, value in focus.items() if not named or key != "after_cmd"))
    return bundle, state.get("frontmost_app"), focus


@dataclass(frozen=True)
class Clarification:
    turn: int
    scope: tuple = field(repr=False)
    choices: tuple[int, ...]
    readonly: bool
    sensitive: bool
    private: bool
    goal: PrimaryGoal | None = field(repr=False)
    issued_at: float = field(default_factory=monotonic)

    @staticmethod
    def ambiguous(text: str, options: Sequence[str]) -> bool:
        words = _normalized(text)
        return sum(_normalized(label) in words for label in options) > 1

    def independent_request(self, text: str, options: Sequence[str]) -> bool:
        return (
            not is_choice_reply(text, self.choices)
            and not self.ambiguous(text, options)
            and independent_instruction(text)
        )

    def accepts(self, text: str, options: Sequence[str], *, started_at: float | None, now: float) -> bool:
        if not 0 <= now - self.issued_at < CHOICE_TTL_S:
            return False
        if started_at is not None and not self.issued_at <= started_at <= now:
            return False
        if self.private or option_ids(options) != self.choices:
            return False
        # A follow-up question without options still carries the task's
        # restrictions, but it owns its answer (e.g. a page number).
        return matches_option(text, options) if options else bool(text.strip())


@dataclass(frozen=True, repr=False)
class ReplyEdit:
    """Keep neither the question nor user-visible field text alive while the editor has focus."""

    question: ReferenceType[Clarification]
    original: int
    editor: int

    @staticmethod
    def _target(state: dict) -> int | None:
        if not named_focus(state) or not state["ax_focus"].get("after_cmd"):
            return None
        return hash((focus_identity(state), state["ax_focus"]["after_cmd"]))

    @classmethod
    def update(
        cls, pause: ReplyEdit | None, question: Clarification | None, before: dict, after: dict
    ) -> tuple[ReplyEdit | None, bool]:
        """Return the outstanding pause and whether the original binding must be invalidated."""
        if pause is None and "editing_reply" not in after:
            return None, focus_identity(before) != focus_identity(after)
        if (
            question is None
            or (pause is not None and pause.question() is not question)
            or before.get("frames_held")
            or after.get("frames_held")
            or not 0 <= monotonic() - question.issued_at < CHOICE_TTL_S
        ):
            return None, True
        if after.get("editing_reply") is True:
            bundle = after.get("frontmost_bundle")
            if not isinstance(bundle, str) or not bundle.strip() or after.get("ax_focus") is not None:
                return None, True
            editor = hash(repr(focus_identity(after)))
            if pause is not None:
                return (pause, False) if editor == pause.editor else (None, True)
            original = cls._target(before)
            if original is not None and bundle != before.get("frontmost_bundle"):
                return cls(ref(question), original, editor), False
        if pause is not None and after.get("editing_reply") is False and cls._target(after) == pause.original:
            return None, False
        return None, True
