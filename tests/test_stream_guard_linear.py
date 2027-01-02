"""StreamGuard keeps exact output, counters and divergence in linear time.

These cases exercise the incremental prefix checks and piece-list slicing of
the guard: plain text after a restart, attempts shorter or longer than the
text already passed on, overlapping deltas, multi-piece gap drains and very
small chunks of multibyte text.
"""

import pytest

from freefall.brain.stream_guard import MAX_PENDING, StreamGuard
from freefall.providers.base import Delta


def _through(chunks):
    g = StreamGuard()
    out = []
    for c in chunks:
        out.append(g.feed(c))
        # Reading `text` mid-stream must always see the same prefix as the fed output.
        assert g.text == "".join(out)
    return "".join(out), g


def test_plain_chunks_join_in_order_and_text_cache_stays_current():
    g = StreamGuard()
    assert g.feed("") == ""
    assert g.text == ""
    assert g.feed("click 1 1\n") == "click 1 1\n"
    assert g.text == "click 1 1\n"
    assert g.feed("done\n") == "done\n"
    assert g.text == "click 1 1\ndone\n"
    assert g.feed("done\n") == "done\n"  # plain text repeats on purpose
    assert g.text == "click 1 1\ndone\ndone\n"
    assert g.diverged is None and g.repeats == g.reordered == g.restarts == 0


def test_plain_stream_in_single_characters_matches_one_chunk():
    reply = 'say "你好，世界"\nclick 10 20\npress cmd+a\ndone "ok"\n'
    chunked, g = _through(list(reply))
    one, g2 = _through([reply])
    assert chunked == one == reply
    assert g.text == g2.text == reply
    assert g.diverged is None and g.missing == 0


def test_delta_stream_in_small_pieces_matches_whole_reply():
    reply = 'click 100 200\ntype "cats"\npress return\ndone\n'
    chunks = [Delta(reply[i : i + 3], i) for i in range(0, len(reply), 3)]
    text, g = _through(chunks)
    assert text == reply and g.text == reply
    assert g.repeats == g.reordered == g.restarts == 0 and g.diverged is None


def test_an_attempt_shorter_than_emitted_text_is_checked_then_diverges():
    g = StreamGuard()
    assert g.feed(Delta("click 1 1\ndone\n", 0)) == "click 1 1\ndone\n"
    # A retry resends only the prefix that already ran: nothing new passes on.
    assert g.feed(Delta("click 1 1\n", 0, attempt=1)) == ""
    assert g.restarts == 1 and g.text == "click 1 1\ndone\n"
    # The retry continues with other second-line text than what already ran.
    assert g.feed(Delta("click 2 2\n", 10, attempt=1)) == ""
    assert g.diverged == "the model started its reply over with different lines"
    assert g.text == "click 1 1\ndone\n"
    # Once diverged every later chunk is swallowed.
    assert g.feed(Delta("click 1 2\ndone\n", 0, attempt=2)) == ""
    assert g.feed("click 1 2\n") == ""


def test_a_retry_matching_the_emitted_prefix_passes_on_only_the_new_tail():
    first = "click 1 1\n"
    g = StreamGuard()
    assert g.feed(Delta(first, 0)) == first
    attempt = [Delta(first, 0, 1), Delta("click 2 2\n", len(first), 1)]
    assert g.feed(attempt[0]) == ""
    assert g.feed(attempt[1]) == "click 2 2\n"
    assert g.text == first + "click 2 2\n" and g.diverged is None


def test_plain_text_mixed_into_a_restart_with_other_lines_diverges():
    g = StreamGuard()
    assert g.feed(Delta("abcdef", 0)) == "abcdef"
    assert g.feed(Delta("ab", 0, attempt=1)) == ""
    # Plain text extends the attempt as-is: "abXY" conflicts with "abcdef".
    assert g.feed("XY") == ""
    assert g.diverged == "the model started its reply over with different lines"
    assert g.text == "abcdef"


def test_plain_text_after_an_empty_restart_continues_and_deltas_join_it():
    g = StreamGuard()
    assert g.feed(Delta("ab", 0)) == "ab"
    assert g.feed(Delta("", 0, attempt=1)) == ""  # empty retry resets the attempt
    assert g.feed("abc") == "c"
    assert g.text == "abc" and g.diverged is None
    assert g.feed(Delta("Z", 3, attempt=1)) == "Z"
    assert g.text == "abcZ"


def test_overlapping_delta_extends_only_the_unseen_tail():
    g = StreamGuard()
    assert g.feed(Delta("click 1 1\n", 0)) == "click 1 1\n"
    # A replay that overlaps the last four characters and continues.
    assert g.feed(Delta("1 1\nclick 2 2\n", 6)) == "click 2 2\n"
    assert g.text == "click 1 1\nclick 2 2\n" and g.diverged is None
    # Fully covered text at the same offset is a repeat.
    assert g.feed(Delta("click 2", 10)) == ""
    assert g.repeats == 1 and g.diverged is None
    # An overlap with different text is not trusted.
    assert g.feed(Delta("XX", 0)) == ""
    assert g.diverged == "the same part of the reply arrived with different text"


def test_pending_deltas_drain_in_offset_order_across_several_pieces():
    g = StreamGuard()
    tail = [Delta("click 3 3\n", 25), Delta("click 2 2\n", 15), Delta("type ", 10)]
    for c in tail:
        assert g.feed(c) == ""
    assert g.missing == 3
    out = g.feed(Delta("click 1 1\n", 0))
    assert out == "click 1 1\ntype click 2 2\nclick 3 3\n"
    assert g.text == out and g.missing == 0 and g.reordered == 3
    assert g.diverged is None


def test_pending_fragment_conflicting_with_new_text_still_stops():
    g = StreamGuard()
    assert g.feed(Delta("click 1 1\n", 0)) == "click 1 1\n"
    assert g.feed(Delta("click 3 3\n", 12)) == ""
    assert g.missing == 1
    # The delta from offset 10 reaches across offset 12 with other text than
    # the waiting fragment.
    assert g.feed(Delta("abZ", 10)) == ""
    assert g.diverged == "the same part of the reply arrived with different text"
    assert g.missing == 0 and g.text == "click 1 1\n"


def test_pending_limit_is_unchanged_for_distinct_offsets():
    g = StreamGuard()
    for i in range(MAX_PENDING):
        assert g.feed(Delta("x", 10 + i)) == ""
    assert g.missing == MAX_PENDING
    assert g.feed(Delta("y", 10 + MAX_PENDING)) == ""
    assert g.diverged == "too many chunks out of order"


@pytest.mark.parametrize("size", [97, 1024, 8192])
def test_long_replies_in_tiny_chunks_emit_every_character_once(size):
    line = 'click 100 200\ntype "hello"\n'
    reply = (line * (size // len(line) + 1))[:size]
    plain, g1 = _through(list(reply))
    assert plain == reply and g1.text == reply and g1.diverged is None
    deltas = [Delta(reply[i : i + 2], i) for i in range(0, len(reply), 2)]
    guarded, g2 = _through(deltas)
    assert guarded == reply and g2.text == reply and g2.diverged is None


def test_a_restart_replaying_a_long_prefix_does_not_reemit_it():
    line = 'say "ok"\n'
    reply = line * 64
    g = StreamGuard()
    assert g.feed(Delta(reply, 0)) == reply
    # A retry resends the whole reply in small deltas and then adds one line.
    replayed = []
    for i in range(0, len(reply), 5):
        replayed.append(g.feed(Delta(reply[i : i + 5], i, attempt=1)))
    assert "".join(replayed) == "" and g.restarts == 1
    assert g.feed(Delta(line, len(reply), attempt=1)) == line
    assert g.text == reply + line and g.diverged is None
