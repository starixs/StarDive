"""Unit tests for Stage 1 dynamic app catalog aligned with macOS ApplicationNames.swift."""

import sys
from pathlib import Path
from unittest.mock import Mock, patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
sys.path.insert(0, str(root.parents[1] / "src"))

import bridge  # noqa: E402
import native  # noqa: E402


def test_parsers_and_aliases():
    assert (
        native._parse_command_exe(r'"C:\Program Files\SampleBrowser\sbrowser.exe" --single-argument %1')
        == r"C:\Program Files\SampleBrowser\sbrowser.exe"
    )
    for path in (
        r"C:\Tools.exe\Browser\browser.exe",
        r"C:\Tools.ExE-preview\Browser Beta\browser.exe",
        r"D:\工具\browser.exe.preview\Browser.EXE",
    ):
        assert native._parse_command_exe(f"{path} --open %1") == path
        assert native._parse_command_exe(path) == path
    assert native._parse_command_exe(r"C:\Browser\browser.exe.bak --open other.exe") is None
    assert native._parse_command_exe(r"\\remote\share\evil.exe %1") is None
    assert native._same_app_image(r"C:\Apps\SampleChat\SampleChat.exe", r"C:\Apps\SampleChat\app\SampleChat.exe")
    assert not native._same_app_image(r"C:\Apps\SampleChat\SampleChat.exe", r"C:\Other\SampleChat.exe")


def test_suggest_app_mac_aligned_strict_rules():
    items = [
        dict(
            key="1,1",
            label="样例聊天 · 最小化",
            exec="SampleChat",
            display_name="样例聊天",
            product_name="SampleChat",
            state="minimized",
        ),
        dict(
            key="2,2",
            label="Sample Browser · 最小化",
            exec="sbrowser",
            display_name="Sample Browser",
            product_name="Sample Browser",
            file_description="Sample Browser",
            state="minimized",
        ),
        dict(key="3,3", label="样例网盘 · 托盘", exec="SampleDrive", display_name="样例网盘", state="tray"),
    ]
    with patch.object(
        native,
        "default_browser",
        return_value=dict(prog_id="SampleBrowserHTM", exe_path=r"C:\Apps\sbrowser.exe", exe_stem="sbrowser"),
    ):
        # Exact self-reported names and system default browser match.
        assert native.suggest_app("样例聊天", items)["exec"] == "SampleChat"
        assert native.suggest_app("SampleChat.exe", items)["exec"] == "SampleChat"
        assert native.suggest_app("Sample Browser", items)["exec"] == "sbrowser"
        assert native.suggest_app("默认浏览器", items)["exec"] == "sbrowser"
        assert native.suggest_app("样例网盘", items)["exec"] == "SampleDrive"
        # Third-party spoken brand aliases and substrings must NOT match.
        assert native.suggest_app("微软浏览器", items) is None
        assert native.suggest_app("谷歌浏览器", items) is None
        assert native.suggest_app("Sample", items) is None
        assert native.suggest_app("不存在软件", items) is None

    # Identity (process stem) strictly outranks localized display name.
    priority_items = [
        dict(key="10,1", label="Notes", exec="other_notes", display_name="Notes", state="visible"),
        dict(key="20,1", label="备忘录", exec="Notes", display_name="备忘录", state="visible"),
    ]
    assert native.suggest_app("Notes", priority_items)["exec"] == "Notes"

    # Tie (>= 2 distinct apps at deciding tier) returns None, never guesses.
    tie_items = [
        dict(key="30,1", label="工具", exec="tool_a", display_name="工具", state="visible"),
        dict(key="31,1", label="工具", exec="tool_b", display_name="工具", state="visible"),
    ]
    assert native.suggest_app("工具", tie_items) is None


def test_prepare_bound_app_background_uses_shownoactivate():
    name, key = "SampleEditor", "100,200"
    api = Mock()
    api.IsIconic.side_effect = [1, 0]
    api.ShowWindowAsync.return_value = 1
    with (
        patch.object(native, "u", api),
        patch.object(native, "_app_windows", return_value={name: (key, 777)}),
        patch.object(native, "_window_identity", return_value=(name, key)),
        patch.object(native, "on_display", return_value=True),
    ):
        state = native.prepare_bound_app(name, key, mode="background")
        assert state == "target_restored", state
        api.ShowWindowAsync.assert_called_once()
        assert api.ShowWindowAsync.call_args.args[1] == native._SW_SHOWNOACTIVATE


def test_bridge_scope_single_screen_only():
    sample_screens = [dict(key="7,0,0,1920,1080", label="显示器 1", pointer=True)]
    with patch.object(bridge, "screens", return_value=sample_screens):
        app_name, desc, pin = bridge.scope(dict(scope="screen", target="pointer"))
        assert app_name is None
        assert "显示器 1" in desc
        assert pin == {"STARDIVE_DISPLAY": "7,0,0,1920,1080"}
        assert bridge.scope(dict(scope="screen"))[2] == {"STARDIVE_DISPLAY": "7,0,0,1920,1080"}
        for bad in (dict(scope="app", target="10,20"), dict(scope="screen", target="")):
            try:
                bridge.scope(bad)
            except bridge.Failure:
                pass
            else:
                raise AssertionError(f"invalid scope/target must be rejected: {bad}")


if __name__ == "__main__":
    test_parsers_and_aliases()
    test_suggest_app_mac_aligned_strict_rules()
    test_prepare_bound_app_background_uses_shownoactivate()
    test_bridge_scope_single_screen_only()
    print("PASS Stage 1 Mac-aligned catalog_loop tests")
