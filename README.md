# wechat-ai-memory

**把 macOS 微信 4.x（多年百万级历史 + 语音 / 图片 / 文档 / 转账 / 合并转发）整理成 ChatGPT Dot、Gemini App、Obsidian 与本地 AI Agent 共享的实时外脑。**

![wechat-ai-memory 封面](./docs/assets/hero-cover.png)

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](./LICENSE)
![Platform: macOS Apple Silicon](https://img.shields.io/badge/Platform-macOS%20WeChat%204.x-black)
![Idle RAM: 0 MB](https://img.shields.io/badge/Idle%20ASR%20RAM-0%20MB-16a34a)
![Read-Only](https://img.shields.io/badge/WeChat%20Client-Strict%20Read--Only-BC5215)

---

## 为什么做这个项目？

很多微信导出工具只干了一半活：**把 SQLite 文本倒出来，但没有整理成 AI 能真正看懂的「活上下文」**：
- 语音条只留一句 `[语音 8秒]`，AI 根本不知道对方说了什么关键决定；
- 图片、PDF 报价单和聊天流水各在各的目录，AI 找不到前因后果；
- 16 GB 内存的 MacBook 常驻挂一个 Whisper 模型太卡，而全量重导 130 万条记录又太伤硬盘。

**`wechat-ai-memory` 专门解决这四个问题**：
1. **全要素原位内联**：语音转写、截图 Apple Vision OCR、本地 PDF/Word/Excel/PPT 正文摘录、转账金额状态、合并转发聊天卡片，**直接内嵌回当年当秒的原始发言气泡旁**。
2. **双视图 + 实时流**：既有给 ChatGPT Dot 每天扫漏的 `00-微信最新动态（近48小时）.md` 和逐日档 `daily/YYYY-MM-DD.md`，也有给 Gemini `@Google Drive` 跨年深搜的双视图：`archive/YYYY/YYYY-MM.md`（按月时间线）+ `chats/<会话>.md`（按联系人/群连续上下文）。
3. **16 GB Mac 零常驻保护**：平时后台完全不驻留任何 AI 模型（**0 MB 闲置内存**）。只有检测到近 15 分钟有新语音时，才瞬时唤起 Apple Silicon Metal 版 `whisper-cli`（实测单条 **`1.66s`**、峰值 `752 MB`），写完缓存立刻释放。
4. **严格只读 & 默认脱敏**：底层基于 [`Popcornnnnnnnn/wechat-mcp`](https://github.com/Popcornnnnnnnn/wechat-mcp)，绝不注入或修改官方微信客户端，默认开启 PII 脱敏（自动屏蔽手机号、身份证、验证码、密码字段及可配屏蔽名单）。

---

## 系统架构与实测指标

![系统全链路架构图](./docs/assets/architecture.png)

```mermaid
flowchart LR
  A["macOS 微信 4.x 本地只读分片<br/>(message/media/attach/file/video)"] --> B["瞬时多模态解析引擎<br/>M4 Metal Whisper · Vision OCR · PyMuPDF"]
  B --> C[("enrichment_cache.sqlite<br/>(WAL 持久化去重缓存)")]
  C --> D1["每 15 分钟 launchd 心跳<br/>48h 动态 + 完整自然日 daily/"]
  C --> D2["每日 03:30 增量追更<br/>当月 archive/ + 7天活跃 chats/ + media/"]
  D1 --> E["ChatGPT Dot / Gemini App / 本地 MCP Agent"]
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

## 效果演示：原位内联 → ChatGPT Dot 每日播报

![效果对比演示](./docs/assets/dot-demo-redacted.png)

---

## 5 分钟快速上手（完整指南见 [`docs/SOP.md`](./docs/SOP.md)）

### 1. 安装系统依赖
```bash
brew install rclone whisper-cpp opus
```

### 2. 安装 `wechat-mcp` 与本仓库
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

### 4. 获取本地只读密钥 & 配置 Drive
1. 在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」为你的终端与 Python 解释器授权；
2. 捕获只读密钥：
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

### 5. 自检、冷启动与启用定时任务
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

## 国内零梯子用法（纯本地 / Obsidian / 国产 AI）

不依赖 Google Drive 或海外大模型订阅也能直接跑完整条流水线：

1. **纯本地 / Obsidian 目录同步**：在 `~/.config/wechat-ai-memory/config.json` 中直接将 `rclone_remote` 填为本地目录路径（如 `~/Documents/Obsidian/WeChat-AI-Memory` 或 iCloud Drive 目录），无需配置 GCP OAuth，`launchd` 每 15 分钟自动将最新动态、语音转写与 OCR 结果增量写入该目录。
2. **国内网盘 / NAS 同步**：也可通过 `rclone config` 指向 **WebDAV（坚果云 / Alist / 自建 NAS）**，写法与 `gdrive:WeChat-AI-Memory` 完全一致。
3. **直接接入国内与本地 AI 工具**：
   - **Obsidian + Copilot / Cursor / Trae / Claude Code**：直接打开生成的 `chats/`、`archive/` 与 `daily/` 标准 Markdown，零云端上传即可跨年深搜；
   - **Cherry Studio / 腾讯 ima / 飞书知识库 / Kimi**：直接导入导出的单人/群 `chats/<会话>.md` 或专题总账，即可追问历史承诺、报价截图与语音要点。

---

## 输出目录结构（云端 / 本地一致）

```text
WeChat-AI-Memory/
├── 00-微信最新动态（近48小时）.md     # ChatGPT Dot 巡检主力入口（每 15 分钟刷新）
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

- **[ChatGPT Dots 定时巡检提示词](./prompts/chatgpt-dots.md)** — 早晚防漏回、抓日程约定、提炼关键群聊与资金变动。
- **[Gemini App / Gem 专属「微信记忆助手」指令](./prompts/gemini-gem.md)** — 自动路由 `chats/`、`archive/`、`02-金钱总账` 与 `media/`。
- **[日常高频 4 句快捷口令](./prompts/quick-commands.md)** — 直接复制 `@Google Drive` 即可开查。

---

## 仓库文档与架构说明

- **[完整部署与排错 SOP](./docs/SOP.md)**：涵盖权限配置、GCP OAuth 防 7 天过期、Colab L4 批量转写与常见错误速查。
- **[技术架构与二进制逆向笔记](./docs/ARCHITECTURE.md)**：`packed_info_data` 图片匹配、`#!OPUS_RAW_V1` 16 字节偏移、`first_daily_midnight()` 防截断设计。

---

## 安全声明、开源协议与 1v1 私有化咨询

1. **合规与隐私边界**：本项目仅作用于你**本机自有微信数据**的只读个人备份与检索，严禁用于未经授权采集他人数据；仓库内示例均已完全脱敏，默认配置开启 PII 脱敏。
2. **开源协议**：因核心依赖 [`Popcornnnnnnnn/wechat-mcp`](https://github.com/Popcornnnnnnnn/wechat-mcp) 采用 GNU GPL v3 协议，本仓库同样遵循 **[GPL-3.0](./LICENSE)** 开源协议。
3. **1v1 私有化架构与落地咨询（可选）**：代码与 SOP 完全开源免费；如果你是高管、一人公司主理人或重度微信业务方，希望跳过终端、权限、语音批处理与专属 Prompt 调优，直接落地属于自己的「微信 + 个人知识库 AI 记忆底座」，欢迎通过本仓库 **GitHub Discussions** 或作者主页渠道留言预约。
4. **致谢上游**：感谢 [`wechat-mcp`](https://github.com/Popcornnnnnnnn/wechat-mcp)、[`whisper.cpp`](https://github.com/ggml-org/whisper.cpp)、[`pilk`](https://github.com/foyoux/pilk) 与 [`rclone`](https://rclone.org/) 提供的优秀底层能力。
