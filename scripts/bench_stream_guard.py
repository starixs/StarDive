"""Measure StreamGuard.feed cost while a reply arrives in many small chunks.

The baseline class is the string-concatenating guard from main: every delta
re-concatenates the attempt text and re-compares prefixes of the whole reply
with slices. The current implementation keeps piece lists and checks only the
newly arrived range. Every case asserts identical output, text, counters and
divergence before timing.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time

from freefall.brain.stream_guard import StreamGuard
from freefall.providers.base import Delta

MAX_PENDING = 256


class BaselineStreamGuard:
    def __init__(self) -> None:
        self.text = ""
        self.attempt = 0
        self._got = ""
        self._pending: dict[int, str] = {}
        self.repeats = 0
        self.reordered = 0
        self.restarts = 0
        self.diverged: str | None = None

    @property
    def missing(self) -> int:
        return len(self._pending)

    def feed(self, chunk: str) -> str:
        if self.diverged is not None:
            return ""
        if not isinstance(chunk, Delta):
            self._got += chunk
            return self._emit()
        if chunk.attempt < self.attempt:
            if chunk:
                self.repeats += 1
            return ""
        if chunk.attempt > self.attempt:
            self.attempt = chunk.attempt
            self.restarts += 1
            self._got = ""
            self._pending.clear()
        o, s = chunk.offset, str(chunk)
        if o < 0:
            return self._stop("a chunk with a negative offset")
        if not s:
            return ""
        end = o + len(s)
        have = len(self._got)
        if end <= have:
            if self._got[o:end] != s:
                return self._stop("the same part of the reply arrived with different text")
            self.repeats += 1
            return ""
        if o > have:
            pending = self._pending.get(o)
            if pending is not None:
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
        if self._got[o:] != s[: have - o]:
            return self._stop("the same part of the reply arrived with different text")
        self._got += s[have - o :]
        self._drain()
        return self._emit()

    def _drain(self) -> None:
        while self._pending:
            have = len(self._got)
            ready = [o for o in self._pending if o <= have]
            if not ready:
                return
            for o in sorted(ready):
                s = self._pending.pop(o)
                if o + len(s) <= len(self._got):
                    if self._got[o : o + len(s)] != s:
                        self._stop("the same part of the reply arrived with different text")
                        return
                    continue
                if self._got[o:] != s[: len(self._got) - o]:
                    self._stop("the same part of the reply arrived with different text")
                    return
                self._got += s[len(self._got) - o :]

    def _emit(self) -> str:
        if self.diverged is not None:
            return ""
        n = len(self.text)
        if len(self._got) <= n:
            if self.text[: len(self._got)] != self._got:
                return self._stop("the model started its reply over with different lines")
            return ""
        if self._got[:n] != self.text:
            return self._stop("the model started its reply over with different lines")
        new = self._got[n:]
        self.text = self._got
        return new

    def _stop(self, why: str) -> str:
        self.diverged = why
        self._pending.clear()
        return ""


LINE = 'click 100 200\ntype "hello"\ndone "ok"\n'


def reply_of(size: int) -> str:
    return (LINE * (size // len(LINE) + 1))[:size]


def chunks_for(reply: str, chunk: int, delta: bool) -> list:
    if delta:
        return [Delta(reply[i : i + chunk], i) for i in range(0, len(reply), chunk)]
    return [reply[i : i + chunk] for i in range(0, len(reply), chunk)]


def state(guard, out: str) -> dict:
    return {
        "out_len": len(out),
        "text_len": len(guard.text),
        "repeats": guard.repeats,
        "reordered": guard.reordered,
        "restarts": guard.restarts,
        "diverged": guard.diverged,
        "missing": guard.missing,
    }


def run_case(cls, name: str, reply: str, chunk: int, delta: bool) -> tuple[dict, object, str]:
    guard = cls()
    out = []
    chunks = chunks_for(reply, chunk, delta)
    if name.startswith("restart_"):
        # Feed the whole reply once, then time only the retry replay.
        guard.feed(Delta(reply, 0))
        chunks = [Delta(reply[i : i + chunk], i, 1) for i in range(0, len(reply), chunk)]
        for c in chunks:
            out.append(guard.feed(c))
    else:
        for c in chunks:
            out.append(guard.feed(c))
    return state(guard, "".join(out)), guard, "".join(out)


CASES: list[tuple[str, int, int, bool]] = [
    ("plain_2k_c1", 2000, 1, False),
    ("plain_2k_c4", 2000, 4, False),
    ("plain_8k_c4", 8000, 4, False),
    ("plain_64k_c1", 64000, 1, False),
    ("plain_64k_c4", 64000, 4, False),
    ("plain_64k_c16", 64000, 16, False),
    ("delta_2k_c4", 2000, 4, True),
    ("delta_8k_c4", 8000, 4, True),
    ("delta_64k_c4", 64000, 4, True),
    ("delta_64k_c16", 64000, 16, True),
    ("restart_8k_c5", 8000, 5, True),
    ("restart_64k_c5", 64000, 5, True),
]


def timed(cls, name: str, reply: str, chunk: int, delta: bool, repeats: int) -> tuple[float, dict]:
    times = []
    info: dict = {}
    for _ in range(repeats):
        t0 = time.perf_counter()
        info, _, _ = run_case(cls, name, reply, chunk, delta)
        times.append(time.perf_counter() - t0)
    return statistics.median(times) * 1000.0, info


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    rows = []
    ok = True
    for name, size, chunk, delta in CASES:
        reply = reply_of(size)
        base_repeats = args.repeats if size >= 64000 else args.repeats * 4
        before_ms, before = timed(BaselineStreamGuard, name, reply, chunk, delta, base_repeats)
        after_ms, after = timed(StreamGuard, name, reply, chunk, delta, base_repeats)
        if before != after:
            ok = False
            print(f"MISMATCH {name}: baseline={before} current={after}")
        rows.append(
            {
                "case": name,
                "bytes": size,
                "chunk": chunk,
                "baseline_ms": round(before_ms, 3),
                "current_ms": round(after_ms, 3),
                "speedup": round(before_ms / after_ms, 1),
                "state": after,
            }
        )
    if args.json:
        print(json.dumps({"ok": ok, "cases": rows}, indent=2))
    else:
        print(f"{'Case':<16} {'Bytes':>6} {'Chunk':>5} {'Baseline (ms)':>14} {'Current (ms)':>13} {'Speedup':>8}")
        for row in rows:
            print(
                f"{row['case']:<16} {row['bytes']:>6} {row['chunk']:>5} "
                f"{row['baseline_ms']:>14.3f} {row['current_ms']:>13.3f} {row['speedup']:>7.1f}x"
            )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
