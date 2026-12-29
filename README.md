# wechat-ai-memory

**与 AI 共享你的全部微信记忆（131 万条聊天、2.2 万条语音、截图、文档与转账）：随时问 AI 翻出原话，每天自动同步消息与待办。**

![wechat-ai-memory 封面](./docs/assets/hero-cover.png)

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](./LICENSE)
[![Platform: macOS Apple Silicon](https://img.shields.io/badge/Platform-macOS%20WeChat%204.x-black)](./docs/SOP.md)
[![Idle RAM: 0 MB](https://img.shields.io/badge/Idle%20ASR%20RAM-0%20MB-16a34a)](#系统架构与实测指标)
[![Read-Only](https://img.shields.io/badge/Client-Strict%20Read--Only-BC5215)](./DISCLAIMER.md)

[先看效果](#先看效果) · [交给 AI Agent 一键装（推荐）](#安装交给-ai-agent-一键装推荐) · [国内零梯子用法](#国内零梯子用法纯本地--obsidian--国产-ai) · [手动安装](#手动安装for-humans) · [免责声明](./DISCLAIMER.md)

> **安全边界说明**：本项目为非官方独立开源工具，与腾讯公司无关联，仅用于你**本机自有微信记录的只读个人备份与知识整理**。无任何遥测、不注入/不修改官方客户端、默认开启敏感信息（PII）脱敏，使用前请先阅读 [DISCLAIMER.md](./DISCLAIMER.md)。

---

## 先看效果

很多导出工具只干了一半活：把纯文本倒进硬盘就吃灰了——语音只剩一句 `[语音 12秒]`，报价截图和 PDF 散在别的文件夹，AI 根本看不懂前因后果，而且过两天新消息来了就断档。

**`wechat-ai-memory` 专门解决两件最日常的事**：
1. **随时直接问 AI 查 7 年旧事**：把语音转写 `[语音转写]`、截图文字 `[图片OCR]`、PDF/Office 正文摘录 `[文件摘要]`、转账状态和合并转发卡片，**全部直接嵌回当年当秒那句对话旁边**。随时问 AI “去年某项目对方语音里确认的报价是多少？”都能翻出带时间戳的原话与原件路径。
2. **每天自动同步最新消息与待办**：每 15 分钟自动增量更新近 48 小时动态与逐日流水，每天凌晨 03:30 自动追更活跃会话；配合 ChatGPT Dot、Gemini App 或本地 Agent，早晚自动告诉你“哪个私聊忘了回、周几约了什么事”。

![效果对比演示](./docs/assets/dot-demo-redacted.png)

*(除日常让 AI 随时查旧事和每日自动同步防漏回外，同一套记忆底座也可按需延伸用于整理客户沟通记录、项目复盘或构建后续个人知识库。)*

---

## 安装（交给 AI Agent 一键装 · 推荐）

如果你平时在用 **Antigravity、Claude Code、Codex 或 Cursor**，不需要一行行自己敲命令。把下面这段话直接发给你的本地 Agent，它会自动完成环境准备与配置，**你只需要在权限授权和首次扫码时手动确认一次**：

```text
请帮我部署开源项目 https://github.com/zitao4588-create/wechat-ai-memory ：
1. 先完整阅读仓库里的 README.md 和 docs/SOP.md，并检查我电脑上的 Homebrew、Python 3.12、rclone、whisper-cpp 和 opus 是否已安装；
2. 帮我创建独立虚拟环境，安装上游只读依赖 Popcornnnnnnnn/wechat-mcp（ChatVault MCP）与本仓库，并下载量化语音模型 ggml-large-v3-turbo-q5_0.bin；
3. 提醒我在系统设置开启完全磁盘访问权限，然后引导我完成一次性只读密钥提取（需要输开机密码或扫码时停下来等我操作）；
4. 问我想同步到「纯本地 Obsidian 目录」「WebDAV/坚果云」还是「Google Drive」，帮我写好默认开启脱敏的 ~/.config/wechat-ai-memory/config.json；
5. 运行 wechat-memory-sync --self-test 和 --dry-run 确认无误后，再帮我安装 launchd 每 15 分钟 + 每日 03:30 自动同步任务。
```

---

## 国内零梯子用法（纯本地 / Obsidian / 国产 AI）

不依赖 Google Drive 或海外大模型订阅也能完整运行：

1. **纯本地 / Obsidian 目录同步**：在 `~/.config/wechat-ai-memory/config.json` 中直接将 `rclone_remote` 填为本地目录路径（如 `~/Documents/Obsidian/WeChat-AI-Memory` 或 iCloud Drive 目录），无需配置 GCP OAuth，`launchd` 每 15 分钟自动将最新动态、语音转写与 OCR 结果增量写入该目录。
2. **国内网盘 / NAS 同步**：也可通过 `rclone config` 指向 **WebDAV（坚果云 / Alist / 自建 NAS）**，写法与 `gdrive:WeChat-AI-Memory` 完全一致。
3. **直接接入本地与国内 AI 工具**：
   - **Obsidian + Copilot / Cursor / Trae / Claude Code / Antigravity**：直接打开生成的 `chats/`、`archive/` 与 `daily/` 标准 Markdown，零云端上传即可跨年深搜；
   - **Cherry Studio / 腾讯 ima / 飞书知识库 / Kimi**：直接导入导出的单人/群 `chats/<会话>.md` 或专题总账，即可追问历史承诺、报价截图与语音要点。

---

## 系统架构与实测指标

16 GB 内存 + 256 GB SSD 机器上最容易踩的坑，就是常驻挂一个 Python Whisper 服务吃掉 2–3 GB 内存。本方案采用 **「平时 0 MB 常驻 + 新语音瞬时唤起即销毁」**：

![系统全链路架构图](./docs/assets/architecture.png)

```mermaid
flowchart LR
  A["macOS 微信 4.x 本地只读副本<br/>(message/media/attach/file/video)"] --> B["瞬时多模态解析引擎<br/>M4 Metal Whisper · Vision OCR · PyMuPDF"]
  B --> C[("enrichment_cache.sqlite<br/>(WAL 持久化去重缓存)")]
  C --> D1["每 15 分钟 launchd 自动同步<br/>48h 动态 + 完整自然日 daily/"]
  C --> D2["每日 03:30 轻量追更<br/>当月 archive/ + 7天活跃 chats/ + media/"]
  D1 --> E["Obsidian / 本地 Agent / ChatGPT Dot / Gemini"]
  D2 --> E
```

### 真实环境实测数据（7 年跨度 · 16 GB M4 MacBook Air）

| 指标项 | 实测结果 | 说明 |
|---|---|---|
| **历史覆盖规模** | `1,317,179` 条消息 / `94` 个月 / `1,705` 个会话 | 双视图：`archive/`（144 MiB）+ `chats/`（113 MiB） |
| **多模态内联总量** | `22,163` 条语音 + `6,793` 张图 OCR + `287` 份文件正文 | 另有 `2,113` 笔转账红包 + `657` 条合并转发全展开 |
| **本机瞬时转写性能** | **`1.66 秒/条`** · 峰值 `752 MB` · **闲置 `0 MB`** | `whisper.cpp` Metal (`ggml-large-v3-turbo-q5_0`) |
| **历史语音冷启动（可选）** | Google Colab L4 四路并行 **`~5.8 CCU`** | 一次性吃掉 `22,092` 条历史 SILK v3（有效率 `99.76%`） |
| **每日凌晨追更耗时** | `~150 – 190 秒` / 天 | 仅刷新当月归档与近 7 天活跃会话，不伤 SSD |

![实测吞吐与工程避坑](./docs/assets/metrics-comparison.png)

---

## 手动安装（For Humans · 完整指南见 [`docs/SOP.md`](./docs/SOP.md)）

### 1. 安装系统依赖
```bash
brew install rclone whisper-cpp opus
```

### 2. 安装上游依赖与本仓库
```bash
git clone https://github.com/Popcornnnnnnnn/wechat-mcp.git ~/.local/share/wechat-mcp
cd ~/.local/share/wechat-mcp
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[media]" && pip install pilk

git clone https://github.com/zitao4588-create/wechat-ai-memory.git ~/Developer/wechat-ai-memory
cd ~/Developer/wechat-ai-memory && pip install -e .
```

### 3. 下载本地量化语音模型（`547 MB`）
```bash
mkdir -p ~/.local/share/wechat-ai-memory/models
curl -fSL -C - \
  -o ~/.local/share/wechat-ai-memory/models/ggml-large-v3-turbo-q5_0.bin \
  "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin"
```

### 4. 提取本地只读密钥 & 配置同步目标
1. 在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」为你的终端与 Python 解释器授权；
2. 捕获本地只读密钥：
   ```bash
   sudo DevToolsSecurity -enable
   wechat-mcp keys --shadow-bootstrap --timeout 180
   wechat-mcp doctor --json
   ```
3. 配置同步目标（**国内推荐直接将 `rclone_remote` 填为本地 Obsidian 目录或 WebDAV；若用 Google Drive，请务必用自建 GCP OAuth 并切到 `Publish App`，避免 403 限流和 7 天过期**，详情见 [`docs/SOP.md`](./docs/SOP.md#四配置同步目标google-drive-或国内纯本地--webdav)）。
4. 复制并编辑配置：
   ```bash
   mkdir -p ~/.config/wechat-ai-memory
   cp config.example.json ~/.config/wechat-ai-memory/config.json
   chmod 600 ~/.config/wechat-ai-memory/config.json
   ```

### 5. 自检、冷启动与开启自动同步
```bash
wechat-memory-sync --self-test          # 单元测试与脱敏校验
wechat-memory-voices --smoke            # 本地 Metal 语音引擎冒烟校验
wechat-memory-export --upload           # 全量双视图导出（可选，历史建库）

export WECHAT_WXID="<your_wxid>"
export WECHAT_DB_DIR="$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/${WECHAT_WXID}/db_storage"
export WECHAT_MEMORY_PYTHON="$(which python)"
./scripts/install_launchd.sh --install  # 开启每 15 分钟 + 每日 03:30 自动同步
```

---

## 输出目录结构（本地 / 云端一致）

```text
WeChat-AI-Memory/
├── 00-微信最新动态（近48小时）.md     # 每日巡检与防漏回主力入口（每 15 分钟刷新）
├── 01-AI读取说明与隐私配置.md          # 给所有 AI 看的目录路由说明
├── 02-金钱往来与转账红包总账.md / .csv # 全量转账、红包与支付账单明细
├── 03-合并转发聊天记录全展开.md       # 所有合并转发记录卡全文展开
├── 04-微信本地文件与资料正文索引.md   # msg/file 全目录与 PDF/Office 正文索引
├── 06-微信收藏与朋友圈归档.md         # 收藏夹与本地缓存朋友圈归档
├── daily/YYYY-MM-DD.md               # 近 90 天完整自然日流水（防截断累加）
├── archive/YYYY/YYYY-MM.md           # 按月全量时间线（每日 03:30 追更当月）
├── chats/<会话名>.md                 # 按联系人/群独立成册（每日 03:30 追更活跃会话）
└── media/{images,files,videos}/      # 原图、原始文档、原始视频可追溯仓库
```

---

## 开箱即用的 AI 提示词包

- **[ChatGPT Dots 定时同步与防漏回提示词](./prompts/chatgpt-dots.md)** — 早晚防漏回、抓日程约定、提炼关键群聊与资金变动。
- **[Gemini App / Gem 专属「微信知识库助手」指令](./prompts/gemini-gem.md)** — 自动路由 `chats/`、`archive/`、`02-金钱总账` 与 `media/`。
- **[日常高频 4 句快捷口令](./prompts/quick-commands.md)** — 直接复制即可跨年深搜历史记录。

---

## 仓库文档与架构说明

- **[完整部署与排错 SOP](./docs/SOP.md)**：涵盖权限配置、纯本地/WebDAV 与 GCP OAuth 防 7 天过期、Colab L4 批量转写与常见错误速查。
- **[技术架构与工程避坑笔记](./docs/ARCHITECTURE.md)**：`packed_info_data` 图片匹配、`#!OPUS_RAW_V1` 16 字节偏移、`first_daily_midnight()` 防截断设计。

---

## 开源协议、免责声明与 1v1 私有化咨询

1. **合规与免责边界**：详见 [DISCLAIMER.md](./DISCLAIMER.md)。本项目仅作用于本机自有数据的只读个人备份与检索，默认开启 PII 脱敏。
2. **开源协议**：因核心依赖 [`Popcornnnnnnnn/wechat-mcp`](https://github.com/Popcornnnnnnnn/wechat-mcp)（ChatVault MCP）采用 GNU GPL v3 协议，本仓库同样遵循 **[GPL-3.0](./LICENSE)** 开源协议。
3. **1v1 私有化架构与落地咨询（可选）**：代码与 SOP 完全开源免费；如果你是高管、一人公司主理人或重度微信业务方，希望跳过终端权限、历史语音批处理与提示词调优，直接落地属于自己的「全量微信 AI 记忆 + 每日同步防漏回底座」（也可按需延伸至客户复盘与年终汇报整理），欢迎通过本仓库 **GitHub Discussions** 或作者主页留言预约。
4. **致谢上游**：感谢 [`ChatVault MCP (wechat-mcp)`](https://github.com/Popcornnnnnnnn/wechat-mcp)、[`whisper.cpp`](https://github.com/ggml-org/whisper.cpp)、[`pilk`](https://github.com/foyoux/pilk) 与 [`rclone`](https://rclone.org/) 提供的优秀底层能力。
