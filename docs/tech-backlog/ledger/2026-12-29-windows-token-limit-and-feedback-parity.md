# Windows 端对齐单次任务 Token 上限设置与过程态失败反馈下线

macOS 端与共享 Python 快脑已将长任务资源护栏统一收敛为「单次任务上限」（默认 `0` 无限制，可选累计总消耗 `100 万 / 200 万 / 500 万 Token`，解除原 64 步与 5 分钟固定截断，仅保留客观死循环停滞熔断），并下线未停任务的过程态单步失败前端展示与灵动岛拖动避让复位。Windows 端对齐改动现已全部落地至 `main`。

## 对齐完成状态

- **已完成 · Windows 设置页（`clients/windows-app/ui` + `session_host.rs` / `brain_manager.rs`）**：在 StarDive 快脑模式（含官方版）的通用操作设置中新增与 macOS 一致的「单次任务上限」选择器（`无限制（默认） / 100 万 Token / 200 万 Token / 500 万 Token`），持久化本地配置并在启动/重连 Python 服务时经 `BrainFingerprint.extra_env` 注入 `FREEFALL_LIVE_MAX_TOKENS`；任务执行、收音、待确认或等待问答期间禁用切换并延迟生效。
- **已完成 · Windows 灵动岛过程反馈（`clients/windows-app/ui/island.js` + `app.js`）**：下线 `stage === "failed_step"` 红标闪烁与「这一步没成功」前端反馈，工作态副标题不展示过程态单步失败，仅在任务真正停止时于右上角展示停止原因；日志与历史照常记录。
- **已完成 · Windows 灵动岛按显示器拖动与复位（`clients/windows-app`）**：已在 `#785` / `#788` 落地按显示器位置记忆、屏幕工作区钳位、右上角回答框避让及双击/`•••` 菜单「恢复默认位置」。

## 待人工真机体验核对

- Windows 真机 WebView2 下核对「单次任务上限」选择器样式、双语切换及灵动岛拖动避让手感。
