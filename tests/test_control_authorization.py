import asyncio

import pytest
from brain_host import as_brain_host
from test_hosted_tasks import hosted, until, ASR


@pytest.mark.parametrize(
    "text,match",
    [
        ("确定，删掉吧。", True),
        ("确定吗？", False),
        ("确定，别删", False),
        ("允许本次。", True),
        ("对", False),
        ("不要允许本次", False),
        ("允许本次吗", False),
        ("允许本次", False),
    ],
)
def test_card_needs_live_mic_and_client_decision(monkeypatch, text, match):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode="drive") as (s, peer, messages):
            s.platform = None
            s.capabilities = set(s.capabilities) | {"ax.controls"}
            s.current = 3
            s.user_tasks.add(3)
            a = s.live
            card = asyncio.create_task(
                s.request(
                    "id",
                    "confirm.request",
                    2,
                    confirm_id="id",
                    cmd_id="step",
                    summary="删除选中的文件吗？",
                    countdown_s=10,
                )
            )
            await until(lambda: any(k == "confirm.request" for k, _ in messages))
            assert next(d for k, d in messages if k == "confirm.request").get("voice")
            a.note_microphone(78, b"\xff" * 640)
            peer.push(ASR + "started", item_id="fresh")
            peer.push(ASR + "completed", item_id="old" if text == "允许本次" else "fresh", text=text)
            await until(lambda: getattr(a, "_answered_control", False))
            replies = [d for k, d in messages if k == "live.transcript" and d.get("confirm_id")]
            assert bool(replies) == match
            if match:
                assert replies[0]["audio_seq"] == 78
            assert not card.done()
            s.resolve("id", False)
            assert not await card
            assert a.confirmation is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "speech,summary,allowed",
    [
        ("确定，删掉吧。", "把这个文件移到废纸篓吗？", True),
        ("确认支付！", "要付款吗？", True),
        ("确定，删掉吧。", "要付款吗？", False),
        ("确认支付", "要删除这个文件吗？", False),
        ("确定吗？", "要付款吗？", False),
        ("确定，先别删", "要删除这个文件吗？", False),
        ("我说的是确认删除", "要删除这个文件吗？", False),
    ],
)
def test_spoken_decision_is_a_complete_answer_to_this_action(speech, summary, allowed):
    from freefall.live.spoken_decision import agrees_with

    assert agrees_with(speech, summary) is allowed


def test_voice_confirmation_stays_stricter_than_typed_dialogue_confirmation():
    from freefall.live.spoken_decision import affirmative, agrees_with, decide_confirmation

    # Casual voice phrases like "允许" / "好的" must not trigger spoken approval.
    for casual in ("允许", "好的", "ok", "allow"):
        assert affirmative(casual) is None
        assert agrees_with(casual, "在终端运行命令") is False
        # Explicit typed dialogue replies in the confirmation input accept them.
        assert decide_confirmation(casual, "在终端运行命令") is True
    assert decide_confirmation("decline", "在终端运行命令") is False
    assert decide_confirmation("停止", "在终端运行命令") is False
    assert decide_confirmation("确定，删掉吧", "要付款吗？") is None
