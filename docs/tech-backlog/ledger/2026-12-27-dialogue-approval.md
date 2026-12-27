# macOS 对话授权

黑色灵动岛继续接收语音输入，右上角只呈现本次需要核对的动作和对象。右侧历史记录不接收审批。授权问题不显示同意、拒绝、可视倒计时或点击提示。普通消歧问题可以保留选项。普通消息发送策略、任务归属、共享范围、目标复核和物理接管规则原样保留。

## 操作边界

- macOS 桌面应用只在当前对话中确认操作。新问题取代旧问题，上一项授权随即失效。未获有效回答、用户接管、请求过期或目标变化时不执行。关麦时不增加文字授权入口。
- 实时语音请求核对请求编号、有效期和提问后的麦克风序号。只有当前用户完整、明确且匹配操作的终稿可以批准。点击、快捷键、辅助功能和程序调用都不能在灵动岛上批准操作。
- 千问快脑仅在首次发出支持对话确认的命令、且客户端明确回报没有投递任何输入时提问。确认后客户端只接受一次对应操作，重新检查进程、画面和控件。即使上次读取辅助功能超时，也要再读一次。重试失败不会再次请求授权。
- 移除客户端本地点击后恢复执行的回调和专用鼠标豁免。无法在当前对话中确认时拒绝本次操作，沿用右上角提示。保留现有跨端协议，独立命令行工具与 Windows 不在本轮变更范围内。

## 验证

- Swift 的 CornerOutputTests、DoubleEscapePauseTests、IslandSessionTests、HeadlessLiveTests、ListeningAudioWatchTests、HighRiskKeyboardAndTimeoutTests 和 ConfirmHandoffAndSendGateTests 覆盖只读展示、停止、音频证据、旧凭据失效、执行前复核和拒绝回退。
- Python 的 test_control_authorization、test_ark_live 和 test_stardive_gate_convergence 覆盖自然口头回答、改口、过期语音、目标变化和单次派发。test_user_action_policy 保留普通发送无需额外授权的用例。
- 本机尚未用真实麦克风验证多轮确认。模拟测试不构成真实付款、删除或发送。
