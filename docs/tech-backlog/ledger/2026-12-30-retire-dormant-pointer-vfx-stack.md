# 清理 Windows 端已下线且处于休眠态的指针动效（Pointer VFX）渲染栈

Windows 桌面端已通过设置项移除与会话强关（`pointer_visual = false`）下线仅存在于 Windows 的操作执行期指针动效（Direct2D 玻璃光标、冰蓝拖尾丝带、点击落点涟漪）；macOS 并无此类执行期光标/拖尾/涟漪动效（macOS 设置中的 `showBuddy` 仅控制非直连安全预检和 `point` 标注的静态 `LandingPointer`）。当前底层指针动效渲染代码已完全不可达，待主下线 PR 合并稳定后单独立 PR 物理删除，避免在功能下线 PR 中混入大面积底层渲染重构。

## 后续物理清理范围

- **`clients/windows/src/win/overlay.rs`**：删除 `WinOverlay::draw_pointer_overlay`、`begin_pointer`、`finish_pointer`、`clear_pointer` 及相关 D2D 指针/拖尾/涟漪绘制路径。
- **`clients/windows/src/draw.rs`**：删除 `PointerSpec`、`PointerFrame`、`PointerState` 及其动画插值与状态机代码（约 450 行）。
- **`clients/core/src/session.rs` 与 `clients/core/src/backend.rs`**：移除 `ClientConfig.pointer_visual`、`begin_pointer_overlay`、`Overlay::{begin_pointer, finish_pointer, clear_pointer}` 及对应核心单测（`clients/core/src/session.rs`、`clients/core/tests/session_fake.rs`），并同步移除 `session_host.rs` 中的 `pointer_visual_for_request` 占位兼容层。

## 保留边界（严禁误删）

- 完整保留 `WinOverlay` / `DrawBoard` 的 `ink.draw` 屏幕标注路径及 `#drawingOn`（「屏幕标注」）开关。
- 完整保留单屏共享选择器中的 `target: "pointer"`（「开始共享时鼠标所在屏幕」 / `Screen under pointer`）。
