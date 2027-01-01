# macOS Developer ID 签名与苹果公证指南（智码星图）

StarDive macOS 分发包复用北京智码星图科技有限公司（`beijing starixs technology co ltd`，Team ID `2AR7MGAGB6`）的 **Developer ID Application** 证书与苹果公证（Notarization）凭据，与 `raixis-desktop` 保持同一套本地与 CI 约定。所有证书与私钥均**不入库**。

## 1. 本机一次性配置（每台打包 Mac 一次）

1. **导入 Developer ID Application 证书**（`.p12` + 密码）到「登录」钥匙串并确认：
   ```bash
   security find-identity -v -p codesigning
   # 应看到：
   # "Developer ID Application: beijing starixs technology co ltd (2AR7MGAGB6)"
   ```
2. **配置 App Store Connect 公证 Profile**（与 `raixis-desktop` 共用 `raixis-notary` 名称）：
   ```bash
   xcrun notarytool store-credentials raixis-notary \
     --key /绝对路径/AuthKey_<KeyID>.p8 \
     --key-id <KeyID> \
     --issuer <IssuerID>
   xcrun notarytool history --keychain-profile raixis-notary
   ```
   若不使用钥匙串 Profile，也可在执行前设置环境变量 `FREEFALL_NOTARY_KEY` / `FREEFALL_NOTARY_KEY_ID` / `FREEFALL_NOTARY_ISSUER`（或兼容 `raixis-desktop` 的 `APPLE_API_KEY` / `APPLE_API_KEY_ID` / `APPLE_API_ISSUER`）。

## 2. 常用签名与发版命令

正式发布还需[独立的 L2、L3、L4 验收证明](benchmark-release.md)。先用 `make dmg-signed-cn` 生成候选，保留该包完成实机验收，再执行发布命令。生产签名、公证、制品摘要及独立用户验收都必须通过。

- **本地开发构建（使用正式 Developer ID 签名，重编后保留 macOS 隐私权限）**：
  ```bash
  make app-signed
  ```
- **正式分发 DMG（预检证书与公证凭据 → Developer ID 签名 → 公证装订 App 与 DMG → Gatekeeper 验收）**：
  ```bash
  make dmg-signed
  ```
- **国内网络环境打包（全程走国内镜像拉取 CPython / PyPI / 语音模型，仍严格执行 SHA-256 哈希锁校验）**：
  ```bash
  make dmg-cn          # 本地测试包（无公证）
  make dmg-signed-cn   # 正式签名 + 公证包
  make release-cn      # 验收通过后分发已有候选包，不再次构建
  ```
  也可单独通过环境变量指定镜像：`FREEFALL_CN_MIRROR=1`、`FREEFALL_PYPI_INDEX`、`FREEFALL_RUNTIME_URL`、`FREEFALL_HF_ENDPOINT`。
- **仅验签不公证（本地快速自测，不提交苹果服务器）**：
  ```bash
  scripts/build_signed_dmg.sh --no-notarize
  ```
- **仅运行预检（不触发编译，数秒内验证证书与公证凭据）**：
  ```bash
  FREEFALL_SIGN_ID="Developer ID Application: beijing starixs technology co ltd (2AR7MGAGB6)" \
    FREEFALL_NOTARY_PROFILE=raixis-notary \
    .venv/bin/python scripts/dmg_brain.py preflight --expected-team 2AR7MGAGB6
  ```

## 3. GitHub Actions 候选构建、验收与上传 OSS（`release` Environment Secrets）

正式标签触发候选制品构建。macOS、Windows、Linux 与热修复按发布模式选择产物，全部对外分发都必须经过 [独立验收](benchmark-release.md)。

1. `version` 任务执行离线检查并确认版本。构建作业保存候选文件，macOS 沿用签名、公证和 Gatekeeper 检查，Windows 保留原有安装检查。
2. `benchmark-acceptance` 生成制品摘要清单。缺少 L2、L3 或 L4 真实验收证据时停止。验收人员必须使用这些候选文件和同一提交，验收后仅重跑失败作业。
3. 通过后才能签发和分发更新、上传热修复及创建 GitHub 草稿。上传工具再次核验即将分发的文件。Windows 单独发布工作流在公开草稿前也会复核安装包和验收证明。

> 未配齐全部 5 项 Apple 签名公证 Secret 时，`publish-oss` 会强制拒绝上传未公证 DMG 到官网自动更新源。

在仓库 **Settings → Environments → `release`** 中配置以下 Secret（兼容 `raixis-desktop` 的 `desktop-build-prod` 命名）：

| 用途 | StarDive 变量名 | 兼容 `raixis-desktop` 变量名 | 说明 |
|---|---|---|---|
| Developer ID `.p12` | `MACOS_CERT_P12` | `CSC_LINK` / `MAC_CERT_P12_BASE64` | `.p12` 的单行 base64 |
| `.p12` 导入密码 | `MACOS_CERT_PASSWORD` | `CSC_KEY_PASSWORD` / `MAC_CERT_PASSWORD` | 导出 `.p12` 时设置的密码 |
| 公证私钥 `.p8` | `NOTARY_KEY` | `APPLE_API_KEY` / `APPLE_API_KEY_P8` | 支持原样 PEM 或单行 base64 |
| 公证 Key ID | `NOTARY_KEY_ID` | `APPLE_API_KEY_ID` | 10 位 App Store Connect Key ID |
| 公证 Issuer ID | `NOTARY_ISSUER` | `APPLE_API_ISSUER` | App Store Connect Issuer UUID |
| 团队校验 | `APPLE_TEAM_ID` | `APPLE_TEAM_ID` | 固定为 `2AR7MGAGB6`，发版时强制校验 Team ID 与 Gatekeeper |
| Ed25519 更新私钥 | `STARDIVE_RELEASE_KEY` | — | `~/.stardive-release-keys/release-ed25519.pk8.pem`（原样 PEM 或 base64） |
| 阿里云 OSS AccessKey ID | `OSS_ACCESS_KEY_ID` | — | 仅需具备 `oss://starixs-downloads/stardive/*` 写权限的 RAM 子账号 |
| 阿里云 OSS AccessKey Secret | `OSS_ACCESS_KEY_SECRET` | — | 对应 AccessKey Secret |

## 4. 应用内自动更新密钥与国内直连源发布

StarDive 内置更新器按以下顺序自动择优（支持 HTTP `Range` 断点续传、自动退避重试与 SHA-256 严格校验）：

1. **阿里云 OSS 国内直连源（首选，免代理）**：`https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/`
2. **智码星图官网镜像（兜底，免代理）**：`https://www.starixs.com/downloads/stardive/`
3. **GitHub Releases（海外兜底）**：`https://github.com/starixs/StarDive/releases`

- **离线 Ed25519 更新密钥**（做法与 `raixis-desktop` 一致）：
  - **私钥仅保存在本机** `~/.stardive-release-keys/release-ed25519.pk8.pem`（目录 `0700`、文件 `0600`；若本机仍放在旧路径 `~/.seeddive-release-keys/release-ed25519.pk8.pem`，发版脚本会自动兼容回退），**绝不提交进仓库**，务必在密码管理器与离线介质至少两处备份（若私钥丢失，旧客户端将无法验证后续自动更新）。
  - **公钥**写入仓库 `src/freefall/update_keys.json` 并随安装包下发。
- **自动生成签名清单**：本机存在私钥时，运行 `make dmg-signed` 或 `make dmg-signed-cn` 会在公证验收通过后自动产出：
  - `dist/StarDive-macOS.dmg`（Developer ID 签名 + 苹果公证装订）
  - `dist/stardive-update.json` 与 `dist/stardive-update.json.sig`（Ed25519 签名并已自校验）
  - `dist/SHA256SUMS`
- **按已验收的制品上传并验活**：运行 `make publish-oss`（或 `scripts/publish_oss.sh`，使用本机 `aliyun` CLI），会自动先验签再按「归档版本包 → 最新包 → 签名与清单」顺序以 `public-read` ACL 发布到 `oss://starixs-downloads/stardive/`，随后自动向公网 OSS 地址发 `Range: bytes=0-0` 与签名回查校验，确保国内直链立即可用。
- **手动单独签发 / 校验清单**：
  ```bash
  .venv/bin/python scripts/sign_update_manifest.py sign --macos-dmg dist/StarDive-macOS.dmg --out-dir dist
  .venv/bin/python scripts/sign_update_manifest.py verify --dir dist
  ```

## 5. Windows 桌面版独立发布（`vwindows-*`）

Windows 与 macOS 独立编号。使用受保护的 `vwindows-X.Y.Z` 标签，重试时可使用 `vwindows-X.Y.Z-rN`。

1. 在本机为 `StarDive-windows-x64.exe` 添加 Authenticode 签名和时间戳，确认发布者为 `Beijing Starixs Technology Co., Ltd`、文件版本为 `X.Y.Z.0`，独立记录 SHA-256。推送标签，在对应的 GitHub Release 草稿中上传安装包。
2. 在该标签上手动运行 **Publish Windows desktop EXE**，填写 `sha256`。`asset_id` 留空时自动查找唯一的草稿和安装包，重试标签没有草稿时回查基础标签。正文依次采用 `release_notes`、`docs/release-notes/<草稿标签>.md`、非占位草稿正文、默认中文下载与校验说明。
3. 经 `release` 环境审批后，工作流核对安装包，签发 Windows 更新清单，上传至阿里云 OSS 的 `stardive/windows/`。公网下载和验签通过后，工作流复核草稿和安装包，替换单行 `SHA256SUMS` 并公开正式版，保留主版本的 Latest 标记。发布链接见运行摘要。
