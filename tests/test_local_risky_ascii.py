"""The offline risk check must answer ASCII text without the Unicode scan.

``RISKY_I18N`` and ``RISKY_I18N_PLAIN`` are long alternations (about 200
branches each). On plain ASCII text most branches cannot match, so ``risky``
answers through an ASCII projection built from the compiled patterns. These
tests pin that the projection is used for ASCII, that it agrees with the full
patterns, and that non-ASCII text still takes the full patterns.
"""

from __future__ import annotations

import random
import re
import string

from freefall.decide import local


def _reference_risky(text: str) -> bool:
    n = local.normalize(text).replace("_", " ")
    seen: set[str] = set()
    for t in (n, local.strip_marks(local._MARKED_SAFE.sub(" ", n))):
        for reading in (t, t.translate(local._LOOKALIKES)):
            if reading in seen:
                continue
            seen.add(reading)
            if (
                local.RISKY.search(reading)
                or local.RISKY_I18N.search(reading)
                or local.RISKY_I18N_PLAIN.search(reading)
            ):
                return True
    return False


def _reference_match(text: str) -> bool:
    return bool(local.RISKY.search(text) or local.RISKY_I18N.search(text) or local.RISKY_I18N_PLAIN.search(text))


def test_projection_is_built_for_both_i18n_patterns():
    assert local._MATCH_I18N_ASCII is not None
    assert local._MATCH_PLAIN_ASCII is not None


def test_ascii_text_goes_through_projection(monkeypatch):
    calls = []
    i18n = local._MATCH_I18N_ASCII
    plain = local._MATCH_PLAIN_ASCII

    def counted(name, fn):
        def match(text):
            calls.append(name)
            return fn(text)

        return match

    monkeypatch.setattr(local, "_MATCH_I18N_ASCII", counted("i18n", i18n))
    monkeypatch.setattr(local, "_MATCH_PLAIN_ASCII", counted("plain", plain))
    assert local.risky("Please open the report and summarize it.") is False
    assert calls == ["i18n", "plain"]


def test_non_ascii_text_keeps_the_full_patterns(monkeypatch):
    calls = []

    def fail(text):
        calls.append(text)
        raise AssertionError("ASCII projection used for non-ASCII text")

    monkeypatch.setattr(local, "_MATCH_I18N_ASCII", fail)
    monkeypatch.setattr(local, "_MATCH_PLAIN_ASCII", fail)
    assert local.risky("删除这个文件") is True
    assert calls == []


def test_ascii_risk_words_match():
    for text in (
        "Delete the draft",
        "send_button",
        "please confirm order",
        "sell 100 shares",
        "mot de passe",
        "se connecter",
        "payments",
        "resend the code",
        "Sign In",
        "I want to delete",
        "confirm order",
        "order now",
        "place an order",
        "log in",
        "checkout",
        "api key",
        "credentials",
        "empty the trash",
        "rm -rf /tmp",
        "buy",
        "transfer 5 usdt",
        "cancel my subscription",
    ):
        assert local.risky(text) is True, text


def test_ascii_safe_text_stays_safe():
    for text in (
        "Please open the report and summarize it.",
        "sell price",
        "withdraw history",
        "redeem code",
        "payload",
        "postcard",
        "spending",
        "deleterious",
        "Paid",
        "open the settings page",
        "show me the weather",
        "I paid yesterday",
        "Deleted Items",
        "seller",
        "buyer",
        "100 usdt",
        "a_b_c",
    ):
        assert local.risky(text) is False, text


def test_non_ascii_risk_words_still_match():
    for text in ("删除这个文件", "清空回收站", "отправить", "Ѕеnd", "submi\u0307t"):
        assert local.risky(text) is True, text
    for text in ("请清空搜索", "pagó"):
        assert local.risky(text) is False, text


def test_ascii_normalize_and_strip_marks_are_identities():
    text = "Please Send_Button Now"
    assert local.normalize(text) == "please send_button now"
    assert local.strip_marks("plain ascii 123") == "plain ascii 123"
    assert local.strip_marks("submi\u0307t") == "submit"


def test_random_ascii_text_agrees_with_reference():
    rng = random.Random(0)
    alphabet = string.ascii_letters + string.digits + " _-.,/:'\n\t"
    seeds = ["send", "delete", "pay", "order now", "mot de passe", "send_button", "100 usdt", "sell price"]
    corpus = list(seeds)
    for _ in range(1200):
        corpus.append("".join(rng.choice(alphabet) for _ in range(rng.randint(1, 40))))
    for word in seeds:
        for _ in range(20):
            pre = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 5)))
            post = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 5)))
            corpus.append(pre + word + post)
    for text in corpus:
        assert text.isascii()
        assert local._match_ascii(text) == _reference_match(text), text
        assert local.risky(text) == _reference_risky(text), text


def test_branch_helpers():
    assert local._branches("a|b") == ["a", "b"]
    assert local._branches("[a|b]|c") == ["[a|b]", "c"]
    assert local._branches("(a|b)|c") == ["(a|b)", "c"]
    assert local._branches("a\\|b") == ["a\\|b"]
    assert local._branches("(a|b") is None
    assert local._branches("a[b") is None
    assert local._branches("a)b") is None
    assert local._consumes_ascii("删除") is False
    assert local._consumes_ascii("send") is True
    assert local._consumes_ascii("[^x]中") is True
    assert local._requires_non_ascii("删除") is True
    assert local._requires_non_ascii("iniciar sesión") is True
    assert local._requires_non_ascii("中?pay") is False
    assert local._requires_non_ascii("(?:中|abc)") is False


def test_projected_builders_agree_with_full_patterns():
    probes = [
        "send",
        "Send",
        "send_button",
        "xpay",
        "pay now",
        "payment",
        "abc",
        "xabc",
        "kx",
        "sx",
        "a",
        "y",
        "x",
        "ax",
    ]
    cases = [
        (r"\b(send|删除|pay)\b", True),
        (r"\b(send|[^x]中|pay)\b", True),
        (r"\b(send|中?pay)\b", True),
        (r"\b(send|中|pay)\b", True),
        (r"\b(send|中)\b", True),
        (r"删除|send|[买買]\s*\d+|pay", False),
        (r"删除|send|(?:中|abc)|pay", False),
        (r"\b(send|(?:\u212a)x|pay)\b", True),
        (r"\b(send|(?:\u017f)x|pay)\b", True),
    ]
    for source, word_bound in cases:
        pattern = re.compile(source, re.I)
        matcher = local._ascii_word_bound(pattern) if word_bound else local._ascii_plain(pattern)
        assert matcher is not None, source
        for probe in probes:
            assert matcher(probe) == (pattern.search(probe) is not None), (source, probe)


def test_builders_decline_shapes_they_cannot_read():
    assert local._ascii_word_bound(re.compile(r"(send|pay)")) is None
    assert local._ascii_word_bound(re.compile(r"send|pay")) is None
    assert local._ascii_word_bound(re.compile(r"\b(send|pay)\b")) is not None
    assert local._ascii_plain(re.compile(r"send|pay")) is not None
