"""What a push-to-talk recording asks for, before anything is planned.

  heard_speech(pcm, rate)   False for silence: nothing is transcribed (or sent
                            to a cloud speech service) for a recording without
                            a single loud enough moment
  clean_transcript(text)    drops the non-speech tags speech-to-text writes for
                            noise ("[BLANK_AUDIO]", "(coughing)", "[gunshot]", "♪")
  is_stop(text)             True when the whole utterance is a stop word
                            ("stop", "arrête", "توقف" ...): the session stops
                            the running task instead of starting a new one

Stop words are whole utterances only, so "stop the timer" stays a task.
"""

from __future__ import annotations

import re
import unicodedata

from .vad import rms_dbfs

# Quieter than this in every 30 ms window: digital or near silence. Far below
# speech from any microphone (about -40 to -15 dBFS), so a quiet speaker
# still gets through; a noisy room does too and is left to the transcript check.
SILENCE_DBFS = -55.0
_WINDOW_S = 0.03


def heard_speech(pcm: bytes, rate: int) -> bool:
    step = max(2, int(rate * _WINDOW_S) * 2)
    return any(rms_dbfs(pcm[i : i + step]) > SILENCE_DBFS for i in range(0, len(pcm), step))


# [BLANK_AUDIO], [ Silence ], (coughs), (music), *laughs*, ♪ ... ♪
_TAGS = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*|[♪♫]+")


def clean_transcript(text: str) -> str:
    """The spoken words only; "" when the transcript holds nothing but noise tags."""
    words = _TAGS.sub(" ", text or "")
    if not any(unicodedata.category(ch)[0] in "LN" for ch in words):
        return ""
    return " ".join(words.split())


def _norm(text: str) -> str:
    """Lower case, no punctuation except ' and -, no combining marks (Arabic
    short vowels, decomposed accents), single spaces."""
    s = unicodedata.normalize("NFD", text.replace("’", "'").lower())
    s = "".join(
        " " if unicodedata.category(ch)[0] == "P" and ch not in "'-" else ch
        for ch in s
        if unicodedata.category(ch) != "Mn"
    )
    return " ".join(s.split()).strip(" '-")


_STOP_WORDS = {
    # English
    "stop",
    "stop it",
    "stop now",
    "stop that",
    "stop stop",
    "cancel",
    "cancel that",
    "cancel it",
    "abort",
    "halt",
    "never mind",
    "nevermind",
    "freeze",
    # French
    "arrête",
    "arrete",
    "arrêtez",
    "arretez",
    "arrête-toi",
    "arrête toi",
    "arrête ça",
    "stoppe",
    "annule",
    "annuler",
    # Spanish, Portuguese
    "para",
    "pare",
    "detente",
    "alto",
    "cancela",
    "basta",
    "parar",
    # German
    "stopp",
    "abbrechen",
    "aufhören",
    "hör auf",
    # Arabic (with and without the article and hamza forms)
    "توقف",
    "وقف",
    "قف",
    "أوقف",
    "اوقف",
    "كفى",
    "إلغاء",
    "الغاء",
    "ألغ",
    "الغ",
    # Hindi, Chinese, Japanese, Korean, Russian
    "रुको",
    "बंद करो",
    "रुक जाओ",
    "停",
    "停止",
    "停下",
    "停一下",
    "停一停",
    "先停一下",
    "停下来",
    "停下來",
    "停吧",
    "停止吧",
    "停一下吧",
    "停手",
    "住手",
    "等一下",
    "等等",
    "先等等",
    "先别动",
    "别动了",
    "算了",
    "不用了",
    "取消吧",
    "取消掉",
    "取消一下",
    "取消操作",
    "取消任务",
    "停下吧",
    "停掉",
    "停掉吧",
    "停掉它",
    "停手吧",
    "停下任务",
    "停止任务",
    "停止当前任务",
    "停止操作",
    # Mandarin usually joins “please” to the verb without a space.
    "请停止",
    "請停止",
    "请停一下",
    "請停一下",
    "别动",
    "別動",
    "取消",
    # Negated continuing actions said on their own ("stop doing that").
    "别继续了",
    "不要继续了",
    "别再继续了",
    "别继续",
    "不要继续",
    "先别继续",
    "别做了",
    "不要做了",
    "不用做了",
    "不做了",
    "先别做了",
    "别弄了",
    "不要弄了",
    "不弄了",
    "先别弄了",
    "别干了",
    "不要干了",
    "不干了",
    "别点了",
    "不要点了",
    "别再点了",
    "算了别点了",
    "不要了",
    "停一停吧",
    "停一下别弄了",
    "别再操作了算了",
    "止めて",
    "やめて",
    "ストップ",
    "止まれ",
    "멈춰",
    "그만",
    "정지",
    "стоп",
    "остановись",
    "хватит",
    "отмена",
}
_STOP_WORDS = {_norm(w) for w in _STOP_WORDS}
_POLITE = r"hey|ok|okay|please|star ?dive|seed ?dive|freefall|s'il te plait|por favor|bitte|من فضلك"
# Mandarin and Cantonese join a polite or urgent lead-in to the stop word
# without a space ("请停下", "快停手", "麻烦停一下"). Check the whole phrase
# (including repeated stops) first, then strip one lead-in at a time and
# require the rest to be a complete stop word on its own, so a full task
# ("请停下音乐", "先停一下音乐") still never matches. A leading 你 is not a
# lead-in: "你不做了？" is a question, not a request to stop.
_ZH_LEAD = re.compile(r"^(?:请你?|請你?|麻烦你?|麻煩你?|帮我|幫我|快(?:点|點)?|赶紧|趕緊|马上|馬上|先|再)")
_LEAD = re.compile(rf"^(?:(?:{_POLITE})\s+)+")
_TRAIL = re.compile(rf"(?:\s+(?:{_POLITE}))+$")


# A Chinese or Japanese transcript can omit either pause in a repeated
# stop. Keep these whole utterances out of the list of repeatable words.
def _joined_forms(word: str) -> tuple[str, ...]:
    return word * 2, word * 3, f"{word} {word * 2}", f"{word * 2} {word}"


_JOINED_STOPS = {
    form for word in _STOP_WORDS if re.fullmatch(r"[\u3040-\u30ff\u4e00-\u9fff]+", word) for form in _joined_forms(word)
}


def _is_stop_word(s: str) -> bool:
    """One stop word, after removing any joined lead-ins ("请停下", "麻烦，停下")."""
    for _ in range(4):
        if s in _STOP_WORDS:
            return True
        m = _ZH_LEAD.match(s)
        if not m or m.end() == len(s):
            return False
        s = s[m.end() :].lstrip()
    return s in _STOP_WORDS


def _repeated_zh_stop(s: str, transcript: str) -> bool:
    # A polite stop like 请停 need not be in the dictionary. Limit this extra
    # match to plain speech so an unfinished quote like “快停快停 still waits.
    if not _ZH_LEAD.match(s) or not re.fullmatch(r"[\u4e00-\u9fff\s，、。！,.!]+", transcript):
        return False
    size = len(s) - s.count(" ")
    for count in (2, 3):
        width, remainder = divmod(size, count)
        if remainder:
            continue
        word = s[:width]
        if s in _joined_forms(word) and _is_stop_word(word):
            return True
    return False


def is_stop(text: str) -> bool:
    transcript = clean_transcript(text)
    s = _norm(transcript)
    s = _TRAIL.sub("", _LEAD.sub("", s)).strip()
    # Mandarin ASR can join the product name and the first Han character.
    # Only a complete stop phrase can win after removing this prefix.
    s = re.sub(r"^(?:star|seed) ?dive(?=[\u4e00-\u9fff])", "", s)
    if s in _JOINED_STOPS or _is_stop_word(s) or _repeated_zh_stop(s, transcript):
        return True
    # "stop, stop" / "arrête arrête" / "请停止，请停止！": each half is one
    # whole stop word, including a lead-in ("请停，请停"), but a joined
    # repeat ("停停 停停") is four stops and stays out.
    parts = s.split()
    return len(parts) in (2, 3) and len(set(parts)) == 1 and _is_stop_word(parts[0])
