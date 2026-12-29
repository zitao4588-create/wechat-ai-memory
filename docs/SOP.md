# 从零部署全流程 SOP（macOS 微信 4.x + Apple Silicon）

这份 SOP 覆盖从环境准备、只读密钥抓取、历史冷启动到每 15 分钟 / 每日 03:30 无人值守全自动同步的完整步骤。预计首次基础部署耗时 **10–15 分钟**。

---

## 一、前置依赖检查

1. **硬件与系统**：macOS（推荐 Apple Silicon M 系列，16 GB 内存即可稳定运行；实测 M4 16 GB 闲置 0 常驻）。
2. **微信版本**：macOS 桌面端微信 **4.x**，且聊天记录已同步到本机（本地目录通常位于 `~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<your_wxid>/db_storage`）。
3. **基础命令行工具**：
   ```bash
   brew install rclone whisper-cpp opus
   ```
   - `rclone`：负责增量同步 Markdown 与媒体原件到 Google Drive；
   - `whisper-cpp`：提供 Metal GPU 加速的 `whisper-cli`，用于 15 分钟内按需瞬时转写新语音；
   - `opus`：提供 `libopus.dylib`，用于解码 WeChat 4.2.1 新版 `#!OPUS_RAW_V1` 语音。

---

## 二、安装 `wechat-mcp` 与 `wechat-ai-memory`

1. 克隆并安装只读底层依赖 `Popcornnnnnnnn/wechat-mcp`（建议独立虚拟环境，如 `~/.local/share/wechat-mcp/.venv`）：
   ```bash
   git clone https://github.com/Popcornnnnnnnn/wechat-mcp.git ~/.local/share/wechat-mcp
   cd ~/.local/share/wechat-mcp
   python3.12 -m venv .venv
   source .venv/bin/activate
   pip install -e ".[media]"
   pip install pilk
   ```
2. 在同一虚拟环境中安装本仓库：
   ```bash
   git clone https://github.com/zitao4588-create/wechat-ai-memory.git ~/Developer/wechat-ai-memory
   cd ~/Developer/wechat-ai-memory
   pip install -e .
   ```
3. 下载本地语音转写量化模型（`ggml-large-v3-turbo-q5_0.bin`，约 547 MB）：
   ```bash
   mkdir -p ~/.local/share/wechat-ai-memory/models
   curl -fSL -C - \
     -o ~/.local/share/wechat-ai-memory/models/ggml-large-v3-turbo-q5_0.bin \
     "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin"
   ```

---

## 三、一次性获取本机数据库只读密钥

为了不关闭 SIP、也不改动官方 `/Applications/WeChat.app` 签名，`wechat-mcp` 采用影子副本一次性提取本机 DB 密钥：

1. 如果当前终端/Python 二进制尚未授予 **完全磁盘访问权限（Full Disk Access）**，请先在 `系统设置 → 隐私与安全性 → 完全磁盘访问权限` 中勾选当前终端以及你的 Python 解释器二进制（这一步是 `launchd` 后台读取微信沙盒目录的关键！）。
2. 执行密钥捕获（期间需按提示输入开机密码并扫码登录一次影子微信，完成后影子副本自动清理）：
   ```bash
   sudo DevToolsSecurity -enable
   wechat-mcp keys --shadow-bootstrap --timeout 180
   wechat-mcp doctor --json
   ```
   确认输出中 `keys_file` 为 `ok`，且 `decrypted_snapshots` 显示消息分片已解密即可。

---

## 四、配置同步目标（Google Drive 或国内纯本地 / WebDAV）

### 方案 A：国内零梯子纯本地 / Obsidian / WebDAV（最快，推荐国内用户）

如果你不想配置 Google Cloud / OAuth，可以直接把产物同步到本地目录（例如 Obsidian Vault、iCloud Drive）或支持 WebDAV 的坚果云 / NAS：
- **纯本地目录**：直接跳过 `rclone config`，在第五步把 `config.json` 里的 `rclone_remote` 改为本地目录路径（例如 `"~/Documents/Obsidian/WeChat-AI-Memory"`），后续可直接在 **Obsidian、Cursor、Trae、Cherry Studio、腾讯 ima、Kimi** 中检索与提问。
- **WebDAV / 坚果云 / NAS**：运行 `rclone config` 添加 WebDAV remote（例如命名为 `webdav`），将 `rclone_remote` 设为 `"webdav:WeChat-AI-Memory"` 即可。

### 方案 B：Google Drive（适配 ChatGPT Dot 与 Gemini `@Google Drive`）

> [!CAUTION]
> **避坑必看：千万不要直接用 `rclone` 默认共享 Client ID，也不要把自建 GCP OAuth 留在「测试（Testing）」状态！**
> - **坑 1**：`rclone` 默认官方共享 Client ID 全球共用限额，极其容易直接返回 `403 rate_limit_exceeded` 导致无法授权；
> - **坑 2**：自建 GCP OAuth 应用若停留在 **Testing（测试状态）**，Google 会强制让 Refresh Token **满 7 天整自动过期**（`invalid_grant`），导致第 8 天同步静默中断。

正确做法：
1. 在自己的 Google Cloud Console 创建一个桌面端（Desktop app）OAuth 客户端，并启用 **Google Drive API**。
2. 在 **Google Auth Platform / OAuth 同意屏幕 → Audience（受众）** 中，点击 **Publish App（发布应用 / In production）**。*注：切换到生产状态不会公开你的 Drive 或改变任何文件权限，仅用于解除 7 天强制过期；自用账号授权时如遇未验证提示点一次“高级 → 前往应用”即可，无需提交 Google 官方审核。*
3. 运行配置并验证连通性：
   ```bash
   rclone config   # 新建名为 gdrive 的 Google Drive remote，填入自己的 client_id 与 client_secret
   rclone lsd gdrive:
   ```

---

## 五、生成隐私与同步配置文件

```bash
mkdir -p ~/.config/wechat-ai-memory
cp ~/Developer/wechat-ai-memory/config.example.json ~/.config/wechat-ai-memory/config.json
chmod 600 ~/.config/wechat-ai-memory/config.json
```

按需修改 `~/.config/wechat-ai-memory/config.json`：
- `rclone_remote`：改为你的远端路径（例如 `gdrive:WeChat-AI-Memory`）；
- `redact_pii`：默认 `true`（自动替换手机号、身份证、验证码与密钥键值对）；仅本人极私密使用可设为 `false`；
- `excluded_contacts` / `excluded_groups` / `include_only_groups`：按需屏蔽广告号或只同步特定核心工作群。

先跑一次本地自检与 `--dry-run`：
```bash
wechat-memory-sync --self-test
WECHAT_WXID=<你的wxid> wechat-memory-sync --dry-run --force
```

---

## 六、历史全量冷启动（百万级多模态一次性建库）

首次运行建议按以下顺序建立完整历史库（全部支持断点续跑）：

1. **缓存本地历史文件正文（`msg/file`）**：
   ```bash
   wechat-memory-files
   ```
2. **历史图片批量解密 + Apple Vision OCR + 上传原图**：
   ```bash
   wechat-memory-ocr --batch-size 200
   ```
   （每次只解密 200 张到系统临时目录，OCR + 上传完毕立即删除临时目录，不占 SSD 空间。）
3. **历史语音全量转写（按存量选择）**：
   - 若历史语音 `< 500` 条：直接本机跑 `wechat-memory-voices --since-days 3650 --limit 500`；
   - 若历史语音有 **上万条（如 2 万+）**：强烈建议用 `colab/` 套件免烧本机，一次只需约 `5.8 CCU`：
     1. 本机打包：`python colab/pack_voices.py` 生成 `/tmp/wechat_voices_pack.sqlite`；
     2. 上传到 Drive 临时目录后在 Colab L4 GPU 上运行 `colab/colab_transcribe_voices.py`（支持 4 路并行分片）；
     3. 下载 `voice_transcripts.jsonl` 并导入缓存：`python colab/import_transcripts.py --jsonl voice_transcripts.jsonl`。
4. **同步原始文件与视频仓**：
   ```bash
   WECHAT_ROOT=~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<your_wxid>
   rclone copy "$WECHAT_ROOT/msg/file"   "gdrive:WeChat-AI-Memory/media/files"  --transfers 3 --checkers 4
   rclone copy "$WECHAT_ROOT/msg/video"  "gdrive:WeChat-AI-Memory/media/videos" --transfers 3 --checkers 4
   ```
5. **生成并上传全量双视图（`archive/` + `chats/`）与专题总账**：
   ```bash
   wechat-memory-export --upload
   wechat-memory-enrich --upload
   ```

---

## 七、开启无人值守双定时调度（15 分钟 + 每日 03:30）

使用仓库内置安装脚本一键渲染并加载两个 `launchd` 服务：

```bash
export WECHAT_WXID="<your_wxid>"
export WECHAT_DB_DIR="$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/${WECHAT_WXID}/db_storage"
export WECHAT_MEMORY_PYTHON="$(which python)"

./scripts/install_launchd.sh --dry-run   # 先校验语法
./scripts/install_launchd.sh --install   # 正式注册到 macOS launchd
```

验证服务状态与单次语音转写引擎：
```bash
wechat-memory-voices --smoke
launchctl print "gui/$(id -u)/com.wechat-ai-memory.drive-sync" | grep -E "state =|last exit code"
launchctl print "gui/$(id -u)/com.wechat-ai-memory.daily-archive" | grep -E "state =|last exit code"
```

---

## 八、常见排错速查

| 现象 | 原因 | 解决方法 |
|---|---|---|
| `launchd` 报 `Operation not permitted` | 后台运行的 Python 解释器缺少「完全磁盘访问权限」 | 把 `which python` 对应的**真实二进制路径**（跟随软链接后）加入系统设置「完全磁盘访问权限」 |
| 上传阶段报 `invalid_grant` | GCP OAuth 处于 Testing 状态满 7 天过期 | 在 GCP 控制台点 **Publish App**，再执行 `rclone config reconnect gdrive:` |
| 新语音显示 `[语音 X秒]` 无转写 | 漏装 `opus` 或未设置模型路径 | 运行 `brew install opus` 并执行 `wechat-memory-voices --smoke` 排查 |
| 微信大版本升级后无法解密 | 客户端升级更换了局部密钥 | 微信登录后重跑一次 `wechat-mcp keys --shadow-bootstrap` |
