"""Measure Traditional Chinese spoken confirmations and declines for pending actions."""

from __future__ import annotations

import argparse
import json

from freefall.live.spoken_decision import affirmative, agrees_with, declined

# Spoken phrases that answer the pending action shown in the summary.
POSITIVE = (
    ("確定", "要刪除這個檔案嗎？"),
    ("確認", "要把「草案」移到廢紙簍嗎？"),
    ("確認刪除", "要刪除這個檔案嗎？"),
    ("確定刪除", "要刪除這個檔案嗎？"),
    ("刪掉吧", "要移到廢紙簍嗎？"),
    ("刪除吧", "要把檔案移至資源回收筒嗎？"),
    ("確定，刪掉吧。", "要把這個檔案移到廢紙簍嗎？"),
    ("確定，刪掉吧。", "要把這個檔案移至資源回收筒嗎？"),
    ("確認執行", "要卸載這個應用程式嗎？"),
    ("確認支付", "要付款嗎？"),
    ("確定支付", "要付款嗎？"),
)

# Phrases that must not approve this summary: wrong action, question or partial sentence.
NEGATIVE = (
    ("確認刪除", "要付款嗎？"),
    ("確認支付", "要刪除這個檔案嗎？"),
    ("確定，先別刪", "要刪除這個檔案嗎？"),
    ("確定嗎？", "要付款嗎？"),
    ("我說的是確認刪除", "要刪除這個檔案嗎？"),
    ("我不要", "要刪除這個檔案嗎？"),
)

# Spoken refusals that must stay a decline.
DECLINES = (
    "拒絕",
    "不允許",
    "別刪了",
    "不要刪了",
    "拒絕執行",
    "別付了",
)


def run() -> dict:
    positives = [
        dict(phrase=phrase, summary=summary, phrase_ok=bool(affirmative(phrase)), allowed=agrees_with(phrase, summary))
        for phrase, summary in POSITIVE
    ]
    negatives = [
        dict(phrase=phrase, summary=summary, allowed=agrees_with(phrase, summary)) for phrase, summary in NEGATIVE
    ]
    declines = [dict(phrase=phrase, declined=declined(phrase)) for phrase in DECLINES]
    return dict(
        summary=dict(
            confirmations_allowed=sum(row["phrase_ok"] and row["allowed"] for row in positives),
            confirmations_total=len(positives),
            wrong_summary_allowed=sum(row["allowed"] for row in negatives),
            wrong_summary_total=len(negatives),
            declines_recognized=sum(row["declined"] for row in declines),
            declines_total=len(declines),
        ),
        positives=positives,
        negatives=negatives,
        declines=declines,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(run(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
