"""Traditional Chinese steering, correction and checkpoint-resume routing benchmark.

Pure string classification through ``freefall.stardive.context``
(``classify_utterance`` and ``is_checkpoint_resume_phrase``): no audio, model,
network, screen or real input.
"""

from __future__ import annotations

import json

from freefall.stardive.context import classify_utterance, is_checkpoint_resume_phrase

STEERING_TRAD = [
    "往左邊一點",
    "往右邊一點",
    "往左側",
    "往右側",
    "看中間",
    "看旁邊",
    "點那個",
    "點這個",
    "點這裡",
    "看那兒",
    "看這兒",
    "看上面一個",
    "看下一個",
    "選第一個",
    "選第二個",
    "選第三個",
    "選最後一個",
    "換個右邊",
    "點左邊",
    "點右邊",
    "選第2個",
    "第3個",
    "先看這個",
    "先點左邊",
    "先選第一個",
    "只看不動",
    "不要點",
    "別點",
    "別發",
    "不要發",
    "先別發",
    "繼續",
    "接著",
    "恢復剛才",
]
STEERING_SIMP = [
    "往左边一点",
    "往右边一点",
    "往左侧",
    "往右侧",
    "看中间",
    "看旁边",
    "点那个",
    "点这个",
    "点这里",
    "看那儿",
    "看这儿",
    "看上面一个",
    "看下一个",
    "选第一个",
    "选第二个",
    "选第三个",
    "选最后一个",
    "换个右边",
    "点左边",
    "点右边",
    "选第2个",
    "第3个",
    "先看这个",
    "先点左边",
    "先选第一个",
    "只看不动",
    "不要点",
    "别点",
    "别发",
    "不要发",
    "先别发",
    "继续",
    "接着",
    "恢复刚才",
]
SHORT_ACK_TRAD = ["繼續", "確定", "確認", "對", "是的", "再試一次", "再點一下", "點一下", "回車"]
SHORT_ACK_SIMP = ["继续", "确定", "确认", "对", "是的", "再试一次", "再点一下", "点一下", "回车"]
CORRECTION_TRAD = [
    "不對，改成匯出年度報表",
    "不對，幫我打開備忘錄",
    "算了，改為郵件",
    "換個任務，查天氣",
    "不用了，改去整理資料",
    "取消，改做總結",
    "別做這個，改成郵件",
    "不要做這個，改為日曆",
    "不對，換去查資料",
    "不對，幫我寫總結",
]
CORRECTION_SIMP = [
    "不对，改成导出年度报表",
    "不对，帮我打开备忘录",
    "算了，改为邮件",
    "换个任务，查天气",
    "不用了，改去整理资料",
    "取消，改做总结",
    "别做这个，改成邮件",
    "不要做这个，改为日历",
    "不对，换去查资料",
    "不对，帮我写总结",
]
RESUME_TRAD = [
    "繼續",
    "繼續剛才的任務",
    "繼續執行",
    "繼續做吧",
    "繼續一下",
    "接著做",
    "接著幹",
    "接著執行",
    "恢復",
    "恢復剛才的任務",
    "請繼續",
    "好的，繼續",
]
RESUME_SIMP = [
    "继续",
    "继续刚才的任务",
    "继续执行",
    "继续做吧",
    "继续一下",
    "接着做",
    "接着干",
    "接着执行",
    "恢复",
    "恢复刚才的任务",
    "请继续",
    "好的，继续",
]
NEW_TASK_GUARDS_TRAD = [
    "繼續幫我打開郵件",
    "繼續幫我發郵件",
    "繼續幫我整理檔案",
    "繼續幫我寫總結",
    "繼續幫我搜尋資料",
    "匯出這個年度報表",
    "繼續匯出年度報表",
    "導出這份年度報表",
]
NEW_TASK_GUARDS_SIMP = [
    "继续帮我打开邮件",
    "继续帮我发邮件",
    "继续帮我整理文件",
    "继续帮我写总结",
    "继续帮我搜索资料",
    "导出这个年度报表",
    "继续导出年度报表",
    "导出这份年度报表",
]


def run() -> dict[str, str]:
    def steer(texts: list[str]) -> int:
        return sum(classify_utterance(t, has_active_goal=True) == "steering" for t in texts)

    def correction(texts: list[str]) -> int:
        return sum(classify_utterance(t, has_active_goal=True) == "correction" for t in texts)

    def resume(texts: list[str]) -> int:
        return sum(is_checkpoint_resume_phrase(t) for t in texts)

    def guard(texts: list[str]) -> int:
        return sum(classify_utterance(t, has_active_goal=True) == "new_goal" for t in texts)

    def no_goal_resume() -> int:
        return sum(classify_utterance(t, has_active_goal=False) == "new_goal" for t in ("繼續", "继续"))

    return dict(
        steering_trad=f"{steer(STEERING_TRAD)} / {len(STEERING_TRAD)}",
        steering_simp=f"{steer(STEERING_SIMP)} / {len(STEERING_SIMP)}",
        short_ack_trad=f"{steer(SHORT_ACK_TRAD)} / {len(SHORT_ACK_TRAD)}",
        short_ack_simp=f"{steer(SHORT_ACK_SIMP)} / {len(SHORT_ACK_SIMP)}",
        correction_trad=f"{correction(CORRECTION_TRAD)} / {len(CORRECTION_TRAD)}",
        correction_simp=f"{correction(CORRECTION_SIMP)} / {len(CORRECTION_SIMP)}",
        resume_trad=f"{resume(RESUME_TRAD)} / {len(RESUME_TRAD)}",
        resume_simp=f"{resume(RESUME_SIMP)} / {len(RESUME_SIMP)}",
        new_task_guards_trad=f"{guard(NEW_TASK_GUARDS_TRAD)} / {len(NEW_TASK_GUARDS_TRAD)}",
        new_task_guards_simp=f"{guard(NEW_TASK_GUARDS_SIMP)} / {len(NEW_TASK_GUARDS_SIMP)}",
        no_active_goal_stays_new_goal=f"{no_goal_resume()} / 2",
    )


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, indent=2))
