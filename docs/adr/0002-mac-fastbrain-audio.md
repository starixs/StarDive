# macOS 快脑默认纯音频输入、20 毫秒分包、控制契约与 0..1000 坐标系

本决策冻结 macOS × 快脑（`qwen-direct:*` 与 `raixis-realtime:qwen3.8-omni-flash-realtime`）专线 Phase F0 的音频模式、分包粒度、跨端协议控制字段与单一坐标系边界。规划与桌面执行的基础边界仍遵守 [原生输入决策](0001-native-input.md)。

## 边界

- **快脑默认纯音频输入，支持双端可选双通道语音回复（默认关闭）**：全部 StarDive 快脑后端保持主执行链路纯文字决策（上游执行连接 `QwenRealtimeAdapter` 的 `session.update` 仍锁定 `modalities: ["text"]`、`input_audio_format: "pcm16"`，不上传工具或额外语音负担到主推理流），并**默认关闭**下行语音播报（`voiceOn = false` / `voiceReply = false` -> `live.start` 发送 `speak: false`），改由灵动岛状态与右上角文字回复/叠加层提供视觉反馈。当用户在 macOS 或 Windows（官方版与开源版一致）的「设置 → 语音」中显式开启「语音回复 / 朗读回复」开关时，客户端在 `live.start` 发送 `speak: true`（受默认开启的紧急开关 `STARDIVE_QWEN_NATIVE_AUDIO=1` 控制，设 `0` 可强制关闭），网关通过独立无图无工具的 `QwenVoiceChannel` 异步播报动作开场白（仅在安全/只读/确认门控通过并真正派发动作后触发；极快任务在开场白出声前完成时自动取消开场白）、中途问题与核实完成汇报，同时完整保留右上角文字卡片，绝不在 StarDive 快脑会话期间触发 macOS `SystemSpeech` 或 Windows WebView `speechSynthesis` 本地朗读。手动模式（`STARDIVE_NATIVE_VAD=0`）与多步续步/纯文字轮保持 `turn_detection: None` 且**不开启** `input_audio_transcription`；macOS 流式非回放快脑首轮默认启用 `semantic_vad_ec`（失败依次降级 `semantic_vad` -> `server_vad`）与仅网关内存消费的 `input_audio_transcription`（`qwen3-asr-flash-realtime`，用于安全拒绝/只读意图边界复核与断线目标恢复），依然不在派发前用 `asr_gate` 阻塞等待转写、不落库、也不向客户端发送任何 `live.transcript(role="user")` 或空闲停麦转写草稿。macOS 客户端灵动岛与屏幕叠加层全链路（含 `QwenDirect`、`SeedRealtime`、`Ark` 及按住说话）统一屏蔽用户转写文字与语音任务标题回显，开源版选择千问时直接收敛到 `qwen-direct:qwen3.8-omni-flash-realtime`（不再分流旧 `qwen:` 后端）。官方版 macOS「设置 → 语音」不提供本机离线转写入口，且启动与运行期忽略残留的 `speechModel` / `voiceLocal` 偏好，避免关闭托管实时语音后陷入无按住说话兜底的状态；开源自编译版保留本机转写能力。开启语音播报时，macOS `PlaybackEcho`（`vDSP` 向量化 256 抽头 NLMS + 粗时延滞回 + 冷启动收敛锁存 + 长静音重置）与 Windows `LocalAec` 同步提供全双工自适应回声消除，且双端均对物理接管实施服务端 `interrupted=true` 边界锁存与立即清播。
- **保 48 kHz A2DP 蓝牙音质**：macOS 采麦通过纯输入 CoreAudio `AUHAL`（启用输入总线 1、禁用输出总线 0）按硬件原生格式采集并经 `PCMConverter` 重采样为 24 kHz 单声道 PCM16，不启用 `VoiceProcessingIO`，也不使用会创建 `CADefaultDeviceAggregate` 的 `AVAudioEngine` 输入链路，避免系统默认输出与所选麦克风分离时触发蓝牙 HFP 降采样、设备抢占重启循环与静默断流。
- **端侧与本地网关职责切分**：macOS Swift 客户端负责采麦、20 ms 固定分包、13 字节二进制帧头封装（`>BdI`）、`CGEventTap` 物理接管、叠加层绘制及落键前本地终审闸；Python 本地网关负责音频门控、VAD、声纹校验、语义 EOU、双轨仲裁、快脑 WS 会话与上下文冷热存储。同一职责不跨端重复维护。
- **PCMChunker 统一 20 ms 分包**：`PCMChunker` 默认 `chunkMs = 20`（24 kHz 下 480 samples / 960 bytes little-endian PCM16），与 Python 侧 16 kHz 20 ms（640 bytes）音频分帧 1:1 对齐，消除原 40 ms 默认分包带来的额外首包缓冲。`PlaybackEcho` 维持 480..960 samples 兼容窗口，不破坏非快脑回声扣减路径。
- **协议 v1 动作控制字段（向后兼容）**：`protocol/freefall-protocol.v1.json` 在 `Commands` 与 `WireCommand` 增补可选控制字段 `frame_ts`（源画面时间戳，用于本地 `frame_ts < last_interrupt_ts` 过期拦截）、`epoch`（单调递增仲裁代际，丢弃过时代际回包）、`elapsed_credit_ms`（`wait` 扣除已经过耗时）与 `readonly_mode`（只读能力锁，客户端硬拒绝可变键鼠动作）。旧客户端可忽略这些可选字段；严格守卫的 `private_click_seq`、`single_window` 与 Windows `after_click` 路径禁止混入上述字段，保留原有白名单与零降级约束。
- **快脑链路 100% 收敛 `0..1000` 坐标系**：发往快脑模型的系统提示、每步元信息、指针坐标与历史回执严禁暴露物理像素宽高（如 `1088x704`），全程仅使用 `0..1000` 归一化网格。协议 `ink.draw` 增补可选 `coord_space`（`"pixels"` | `"norm_1000"`）、`frame_ts` 与 `epoch`，并新增能力位 `ink.norm1000`；声明该能力的客户端直接接收 `0..1000` 标注坐标并由客户端单次映射到全局显示坐标，旧客户端保留像素坐标回退。快脑向共享执行通道 `computer.commands` 下发动作时，仅在网关边界单次转换以兼容共享安全闸与跨端执行器，像素值不回流给模型。

**巡航尺寸是端侧与网关分工的例外。** macOS StarDive 巡航时，客户端用 `Mapping.alignedFrameSize` 直接采集按 32×32 像素分块对齐的画面，网关可复用尺寸和字节数均合规的 JPEG，避免整帧重编码。显式指定长边上限的高清请求仍按 `Mapping.frameSize` 采集。[Swift 测试](../../app/Tests/FreefallCoreTests/MappingAndPlanTests.swift)和 [Python 测试](../../tests/test_fastbrain_codec_ipc_fastpath.py)用[同一组尺寸样例](../../tests/fixtures/tile_grid_parity.json)逐项核对输出宽高。

## 本机个人声纹

开源版和官方版均在「设置 → 语音」提供可选声纹，不进入首次引导。仅用户点击准备时下载模型并逐文件校验 SHA-256。录入使用 ERes2NetV2 和 Silero v5，流式检测优先使用 FireRedVAD 与配套 CMVN。10 秒录音经内存管道送到本机服务，模板按当前麦克风 UID 的 SHA-256 摘要独立存放在本机专用钥匙串项（`owner-v1-<sha256[:24]>`；未指定或 `default` 时兼容旧槽位 `owner-cam-v1`），避免切换不同麦克风（如领夹麦与 MacBook 内置麦）因信道失配误拒本人声音。单独录入和重录后均关闭，用户须单独开启。Mac 所有者的快脑会话启动时按当前解析出的活跃麦克风 UID 读取对应开关与模板；当前麦克风未录入或关闭时 Session 传入 `None`，快脑内部沿用停用态，不做声纹推理。开启后若组件、权重或模板不可用，停止启动并提示修复或关闭。

模型目录为 `speaker-eres2netv2-v1`。钥匙串按模型摘要隔离，旧 CAM++ 模板需重录。Apple Silicon 本机通过 sherpa-onnx 提取 1 秒语音向量平均约 22 ms。在线声纹门控默认基础阈值为 `0.45`（支持环境变量 `STARDIVE_SPEAKER_THRESHOLD` 覆盖），保留起声前最多 160 ms 字头上下文与起声后的连续语音波形避免分片拼接畸变；日常短指令在收句（`final=True`）时有声时长达到 `0.30s` 即可完成验主（短于 `1.0s` 的短口令在收句终验采用自适应折扣，默认 `0.40`，最低不低于 `0.38` 或 `defer_floor`），不再因不足 0.45 秒或短句相似度略低被误拒；1 秒初验落在边界区间（`0.28 <= score < threshold`）时保持零上传不腰斩，待整句结束后按全句复验一次（由 [Mac 声纹执行锁测试](../../tests/test_mac_speaker_lock.py) 与 [语音拨号性能测试](../../tests/test_fastbrain_voice_dial_perf.py) 验证）。评估日志按固定枚举记录 `speaker_reason` 与数值 `speaker_similarity`（不含音频或转写）。

## 按麦克风校准收音

「设置 → 语音」按所选输入设备的 UID 绑定本机档案，跟随系统时解析默认输入。用户可以直接用自动档，也可以保持自然环境 3 秒，再按正常距离朗读 10 秒。连续的 24 kHz 单声道 PCM16 经标准输入交给本机网关，重采样至 16 kHz 后按 20 毫秒帧估计底噪、有效人声和信噪比。校准不保存录音。仅在用户勾选且本机模型就绪时用朗读段更新声纹，保留已有开关状态，首次录入保持关闭。档案变更在下一次快脑会话读取，无需重启服务。

安静独处降低起声门槛，自动档兼顾轻声和底噪，近场抗扰提高能量及语音概率要求。关门时用最近 50 个非发声帧的 RMS 中位数跟踪底噪，升高和下降的平滑系数分别为 0.08 和 0.04。开门后冻结底噪并降低维持门槛，避免切掉轻声尾音。声学门控无法可靠区分响度接近的旁人和本人。

同一包的 VAD 结果同时驱动原默认门和当前门，只有当前门能派发。每 60 秒及结束时记录窗口统计，每句只记录数值与结果分类。评估日志保留设备显示名和 UID 的 12 位 SHA-256 摘要，不写录音、转写、声纹或原始 UID。超过 2 MiB 时保留最近约一半完整行。用 `stardive mic-calibrate report --days 7` 查看各设备、档位、校准状态和环境下的开门率，加 `--json` 可导出分组结果。低于 −45 dBFS 为安静，高于 −32 dBFS 为嘈杂，其间为日常。报表底噪取窗口中位数的中位数和窗口 P95 的 P95。两门独开次数用于定位可能的误开或漏听。判断真实误开率和显著性仍需跨环境实测及独立标注。

[校准、影子对照与隐私回归](../../tests/test_mic_calibration.py)、[状态回读](../../app/Tests/FreefallCoreTests/MicCalibrationFlowTests.swift)和[双阶段录音、取消及设备选择](../../app/Tests/FreefallAppTests/MicCalibrationTests.swift)覆盖上述路径。

## 长口语与短指令

- 默认不按单句时长或累计字节截断。验主后持续流式发送，保留待验主缓冲保护、入口积压检查和无神经模型时约 750 ms 的稳态底噪逃逸。传输可单独限制未发完的字节。断句和续说仍在内存保留本句音频。
- 有效发声不计前置静音和句中停顿。短明确指令静音 300 ms 收口，语义探测返回前不预跑。累计发声达到 3500 ms 后禁止预跑，完整或不确定句等待 1100 ms，连接词或未落地的改口等待 1600 ms。短句改口等待 900 ms。识别到急停立即收口。
- 16 kHz 流式 FireRedVAD 每包处理两帧，保留 240 个重叠样本。以 0.5 概率阈值和 100 ms 持续门在本机回放，1 倍与 2.5 倍风扇混音均检出 14/14，纯风扇、咳嗽、静音和 20–80 ms 脉冲均未开门。安装包内置 `firered_vad.onnx` 与 `cmvn.json`，支持标准 `onnxruntime` 或直接经由 `sherpa_onnx` 内置 `libonnxruntime` C API 零依赖运行（数值逐位一致）。macOS 快脑语音会话**严格锁定 FireRedVAD、禁止降级**（绝不静默降级至 Silero v5 或 RMS/ZCR 能量启发式）：缺权重、摘要不符或运行时不可用时直接阻断启动（`LiveStartError`）并提示修复。

## 验收与尚未覆盖

- 跨端协议契约：`make test-protocol`（[test_protocol_spec.py](../../tests/test_protocol_spec.py)、[ProtocolSpecTests.swift](../../app/Tests/FreefallCoreTests/ProtocolSpecTests.swift)、[core spec.rs](../../clients/core/tests/spec.rs)、[protocol spec.rs](../../clients/protocol/tests/spec.rs)）、`make test-lines-parity` 与 `make test-gate-parity`。
- 20 ms 分包、纯输入 AUHAL 采集与路由故障上报：[ClientTests.swift](../../app/Tests/FreefallClientTests/ClientTests.swift)、[RecordingLifecycleTests.swift](../../app/Tests/FreefallClientTests/RecordingLifecycleTests.swift)、[MicRouteChangeTests.swift](../../app/Tests/FreefallClientTests/MicRouteChangeTests.swift)、[HeadlessLiveTests.swift](../../app/Tests/FreefallClientTests/HeadlessLiveTests.swift) 与 [ListeningAudioWatchTests.swift](../../app/Tests/FreefallAppTests/ListeningAudioWatchTests.swift)。
- 快脑 `0..1000` 坐标收敛与控制字段透传：[test_fastbrain_f0_contract.py](../../tests/test_fastbrain_f0_contract.py)、[test_stardive_core.py](../../tests/test_stardive_core.py)、[test_qwen_direct_session.py](../../tests/test_qwen_direct_session.py) 与 [GuideTests.swift](../../app/Tests/FreefallClientTests/GuideTests.swift)。
- Phase F1 的离线测试覆盖[音频门控与静默零上传](../../tests/test_fastbrain_audio_gate.py)、[按需连接与空闲释放](../../tests/test_lazy_transport.py)、[托管拨号和临时拒绝](../../tests/test_hosted_dial.py)及 [Mac 声纹执行锁](../../tests/test_mac_speaker_lock.py)。
- Phase F2 的离线测试覆盖[动态语句结束判定](../../tests/test_fastbrain_eou.py)、[停止、纠正、追加与吸收四分支仲裁](../../tests/test_fastbrain_arbiter.py)和[全双工端到端行为](../../tests/test_fastbrain_full_duplex_e2e.py)。
- [本机命令与会话接入](../../tests/test_speaker_profile_cli.py)、[设置状态机](../../app/Tests/FreefallCoreTests/SpeakerProfileFlowTests.swift)与[模拟采麦和本机管道](../../app/Tests/FreefallAppTests/SpeakerProfileTests.swift)覆盖录入、开关、删除、取消与状态回读。
- 原生纯音频无上游 ASR 与全链路零用户转写上屏：[test_ws_reconnect_memory.py](../../tests/test_ws_reconnect_memory.py)、[test_stardive_readonly.py](../../tests/test_stardive_readonly.py)、[test_voice_pause_decoupled_task.py](../../tests/test_voice_pause_decoupled_task.py)、[ContinuityTests.swift](../../app/Tests/FreefallAppTests/ContinuityTests.swift)、[ListeningAudioWatchTests.swift](../../app/Tests/FreefallAppTests/ListeningAudioWatchTests.swift)、[DecoupleVoicePauseFromTaskTests.swift](../../app/Tests/FreefallAppTests/DecoupleVoicePauseFromTaskTests.swift)、[QwenDirectEntryTests.swift](../../app/Tests/FreefallAppTests/QwenDirectEntryTests.swift) 与 [RaixisAppTests.swift](../../app/Tests/FreefallAppTests/RaixisAppTests.swift)。关闭上游 ASR 后，仅依赖词面规则的 `readonly_intent`、`display_readonly` 与纯口述敏感意图判断只在 `local_transcript` 可用时生效，无本地转写的纯音频首轮仍依赖模型理解、客户端共享范围、`guide`/`dry-run` 模式与 `ClientSession` 控件级终审闸；历史窗口（`HistoryView`）继续展示带标题的 `task.updated` 记录（原生 `QwenDirect` 语音轮不产生语音标题，文字输入与旧按住说话链路仍保留任务历史标题）。
- 原生语义断句与薄本机门控（macOS 流式非回放快脑会话默认 `STARDIVE_NATIVE_VAD=semantic_vad_ec`，可设 `0`/`off` 回退旧本地双工）：[Qwen 原生语义断句测试](../../tests/test_qwen_native_vad.py)覆盖 FireRedVAD 起声零上传、首帧与说话中 ≤1 fps 帧同步、无 `speech_started` 噪声中止、空闲断开、`semantic_vad_ec -> semantic_vad -> server_vad` 参数协商降级、续步动态切换 `turn_detection=None`、忙时插话及待确认期间的像素隔离；[本机声纹命令与按 UID 隔离回归](../../tests/test_speaker_profile_cli.py)与 [校准与声纹回归](../../tests/test_mic_calibration.py)覆盖按麦克风 UID 独立存取与切麦隔离。
- 尚未覆盖 DMG 权重打包、声纹真机标定、蓝牙 48 kHz A2DP 连续 30 分钟长稳测试、线上锐识网关对 `semantic_vad_ec` 字段的透传探针及 10 分钟静默真实账单对账。Swift 侧完整 `frame_ts < last_interrupt_ts` 终审闸与 `sharingType = .none` 共享隐身仍归 Phase F3，会议软件共享真机实测归 Phase F4。
