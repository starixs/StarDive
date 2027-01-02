"""Run each streamed line once.

A planner's reply reaches the brain as text deltas, and the brain runs each
command line as soon as it is complete. Transports can hand over the same text
twice: a chunk delivered again, chunks out of order, a reconnect or a retried
turn that starts the reply over. Without a guard the parser would see
`click 10 20` twice and click twice.

Providers that can see repeats yield `providers.base.Delta`s (text plus its
offset in the reply and the attempt it belongs to). `StreamGuard` turns them
back into the reply's text, in order and once:

- a chunk the brain already has (same offset, same text) is dropped;
- a chunk that arrives ahead of a gap waits until the gap is filled;
- a new attempt passes on only the text beyond what already ran, after
  checking that it starts with that text. A new attempt that disagrees with
  lines that already ran is a different plan: the guard says so
  (`diverged`) and the turn stops, so the planner looks at the screen again
  instead of running half of two plans.

Plain `str` deltas carry no position and pass through unchanged: the model
may write the same line twice on purpose (scroll down, then scroll down).

Both texts are kept as piece lists (append-only chunks with cumulative end
offsets) instead of one growing string. Appending a delta is O(1), and checking
only the newly arrived range against the emitted text keeps a reply delivered
in many small chunks linear in its length rather than quadratic.
"""

from __future__ import annotations

from bisect import bisect_right

from ..providers.base import Delta

MAX_PENDING = 256  # chunks waiting for a gap; beyond this the stream is broken


def _slice(parts: list[str], ends: list[int], start: int, end: int) -> str:
    """The characters in `[start, end)` of the text stored in `parts`, like
    `str[start:end]`. `ends[i]` is the end offset of `parts[i]`."""
    if start >= end:
        return ""
    i = bisect_right(ends, start)
    pos = ends[i - 1] if i else 0
    out: list[str] = []
    while i < len(parts) and pos < end:
        part = parts[i]
        lo = start - pos if start > pos else 0
        hi = end - pos
        if hi >= len(part):
            out.append(part[lo:] if lo else part)
            pos = ends[i]
            i += 1
        else:
            out.append(part[lo:hi])
            break
    if not out:
        return ""
    return out[0] if len(out) == 1 else "".join(out)


class StreamGuard:
    def __init__(self) -> None:
        self._text_parts: list[str] = []  # what was passed on: the reply as the parser sees it
        self._text_ends: list[int] = []
        self._text_len = 0
        self._text_cache: str | None = ""
        self.attempt = 0
        self._got_parts: list[str] = []  # this attempt's text, contiguous from offset 0
        self._got_ends: list[int] = []
        self._got_len = 0
        self._matched = 0  # leading chars of _got already checked equal to _text
        self._pending: dict[int, str] = {}  # offset -> text, ahead of a gap
        self.repeats = 0  # chunks dropped as already seen
        self.reordered = 0  # chunks that waited for an earlier one
        self.restarts = 0  # attempts after the first
        self.diverged: str | None = None  # why the stream cannot be trusted

    @property
    def text(self) -> str:
        if self._text_cache is None:
            self._text_cache = "".join(self._text_parts)
        return self._text_cache

    @property
    def missing(self) -> int:
        """Chunks still waiting for a gap that was never filled."""
        return len(self._pending)

    def _append_got(self, text: str) -> None:
        if not text:
            return
        if type(text) is not str:
            text = str(text)
        self._got_parts.append(text)
        self._got_len += len(text)
        self._got_ends.append(self._got_len)

    def _append_text(self, text: str) -> None:
        if not text:
            return
        self._text_parts.append(text)
        self._text_len += len(text)
        self._text_ends.append(self._text_len)
        self._text_cache = None

    def feed(self, chunk: str) -> str:
        """The new text to pass on ("" when the chunk adds nothing yet)."""
        if self.diverged is not None:
            return ""
        if not isinstance(chunk, Delta):
            # A reply already fully matched just grows: the appended chunk is
            # the whole delta, with no earlier prefix to compare again.
            if self._matched == self._got_len == self._text_len:
                if not chunk:
                    return ""
                text = chunk if type(chunk) is str else str(chunk)
                self._got_parts.append(text)
                self._got_len += len(text)
                self._got_ends.append(self._got_len)
                self._text_parts.append(text)
                self._text_len += len(text)
                self._text_ends.append(self._text_len)
                self._text_cache = None
                self._matched = self._got_len
                return text
            self._append_got(chunk)
            return self._emit()
        if chunk.attempt < self.attempt:
            if chunk:  # late text from an attempt that was replaced
                self.repeats += 1
            return ""
        if chunk.attempt > self.attempt:
            self.attempt = chunk.attempt
            self.restarts += 1
            self._got_parts.clear()
            self._got_ends.clear()
            self._got_len = 0
            self._matched = 0
            self._pending.clear()
        o, s = chunk.offset, str(chunk)
        if o < 0:
            return self._stop("a chunk with a negative offset")
        if not s:
            return ""
        end = o + len(s)
        have = self._got_len
        if end <= have:
            if _slice(self._got_parts, self._got_ends, o, end) != s:
                return self._stop("the same part of the reply arrived with different text")
            self.repeats += 1
            return ""
        if o > have:
            pending = self._pending.get(o)
            if pending is not None:
                # A replay can end at a different boundary. Keep the longer
                # fragment if the two agree on their overlap.
                if pending.startswith(s):
                    self.repeats += 1
                    return ""
                if not s.startswith(pending):
                    return self._stop("the same part of the reply arrived with different text")
            elif len(self._pending) >= MAX_PENDING:
                return self._stop("too many chunks out of order")
            self._pending[o] = s
            self.reordered += 1
            return ""
        if o < have and _slice(self._got_parts, self._got_ends, o, have) != s[: have - o]:
            return self._stop("the same part of the reply arrived with different text")
        tail = s[have - o :]
        self._got_parts.append(tail)
        self._got_len += len(tail)
        self._got_ends.append(self._got_len)
        if not self._pending:
            if self._matched == have:
                if have == self._text_len:
                    self._text_parts.append(tail)
                    self._text_len += len(tail)
                    self._text_ends.append(self._text_len)
                    self._text_cache = None
                    self._matched = self._got_len
                    return tail
                if have < self._text_len:
                    # Still replaying a prefix of the text that already ran.
                    upto = have + len(tail)
                    check_end = min(upto, self._text_len)
                    if tail[: check_end - have] != _slice(self._text_parts, self._text_ends, have, check_end):
                        return self._stop("the model started its reply over with different lines")
                    if upto <= self._text_len:
                        self._matched = upto
                        return ""
                    new = tail[self._text_len - have :]
                    self._append_text(new)
                    self._matched = self._got_len
                    return new
            return self._emit()
        self._drain()
        return self._emit()

    def _drain(self) -> None:
        while self._pending:
            have = self._got_len
            ready = [o for o in self._pending if o <= have]
            if not ready:
                return
            for o in sorted(ready):
                s = self._pending.pop(o)
                have = self._got_len
                if o + len(s) <= have:
                    if _slice(self._got_parts, self._got_ends, o, o + len(s)) != s:
                        self._stop("the same part of the reply arrived with different text")
                        return
                    continue
                if _slice(self._got_parts, self._got_ends, o, have) != s[: have - o]:
                    self._stop("the same part of the reply arrived with different text")
                    return
                self._append_got(s[have - o :])

    def _emit(self) -> str:
        """The part of this attempt beyond what already ran, once this
        attempt agrees with everything that ran."""
        if self.diverged is not None:
            return ""
        n, m = self._text_len, self._got_len
        if m <= n:
            if self._matched < m:
                if _slice(self._got_parts, self._got_ends, self._matched, m) != _slice(
                    self._text_parts, self._text_ends, self._matched, m
                ):
                    return self._stop("the model started its reply over with different lines")
                self._matched = m
            return ""
        if self._matched < n:
            if _slice(self._got_parts, self._got_ends, self._matched, n) != _slice(
                self._text_parts, self._text_ends, self._matched, n
            ):
                return self._stop("the model started its reply over with different lines")
            self._matched = n
        new = _slice(self._got_parts, self._got_ends, n, m)
        self._append_text(new)
        self._matched = m
        return new

    def _stop(self, why: str) -> str:
        self.diverged = why
        self._pending.clear()
        return ""
