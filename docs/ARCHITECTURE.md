# 技术架构详解（Architecture）

`wechat-ai-memory` 的设计目标非常克制：**绝对只读微信本地数据库、不注入修改官方客户端、在 16 GB 内存 Mac 上保持 0 MB 模型常驻、同时让任意跨端 AI（ChatGPT Dot / Gemini / Claude / 本地 Agent）无缝看懂多年上下文与多模态媒体。**

---

## 一、核心模块职责

| 模块（`src/wechat_ai_memory/`） | 职责 | 触发频率 | 内存特征 |
|---|---|---|---|
| `paths.py` | 统一收敛环境变量与默认路径，零私人硬编码 | 全局导入 | `< 1 MB` |
| `drive_sync.py` | 15 分钟增量主控：48h 动态、自然日 `daily/`、按需新语音/新图/新文件内联、`rclone --checksum` 上传 | 每 15 分钟（`launchd`） | 平时 `< 80 MB`，有新语音瞬时 `~750 MB` |
| `transcribe_voices.py` | SILK v3 + WeChat 4.2.1 `#!OPUS_RAW_V1` 解码 + 瞬时调用 `whisper-cli` Metal 批转写 | 按需 / 每日兜底 | 跑完即释放，闲置 `0 MB` |
| `ocr_images.py` | 批量解密全尺寸 `.dat` 原图 + Apple Vision 原生 OCR + 上传 `media/images/` | 历史批跑 / 每日兜底 | 分批清理临时目录，`< 100 MB` |
| `cache_files.py` | 提取 `msg/file/` 下 PDF / Word / Excel / PPT / TXT / ZIP 正文摘录 | 冷启动 / 每日增量 | `< 80 MB` |
| `unified_export.py` | 流式双视图导出（`archive/YYYY/YYYY-MM.md` + `chats/<会话>.md`），支持 `--incremental-days` | 冷启动 / 每日追更 | 双缓冲落盘，`< 260 MB` |
| `deep_enrich.py` | 导出金钱往来总账 CSV/MD、合并转发全集、本地文件全索引、收藏与朋友圈、存量台账 | 冷启动 / 每周日全量 | `< 200 MB` |
| `daily_archive.py` | 每日 03:30 编排器：周一至六追更当月 + 近 7 天活跃会话，周日全量校对 | 每日 03:30（`launchd`） | 顺序执行，峰值 `< 300 MB` |

---

## 二、持久化缓存 Schema（`enrichment_cache.sqlite`，WAL 模式）

所有重计算结果（语音转写、图片 OCR、文档摘录）均按主键增量落库，确保永远不重复跑计算：

```sql
CREATE TABLE IF NOT EXISTS voice_transcripts (
    svr_id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    duration_sec REAL,
    model TEXT,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS image_ocr (
    img_key TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    width INTEGER,
    height INTEGER,
    drive_rel_path TEXT,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS file_texts (
    file_name_norm TEXT PRIMARY KEY,
    file_name TEXT NOT NULL,
    drive_rel_path TEXT,
    file_size INTEGER,
    text_excerpt TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
```

---

## 三、逆向踩坑与底层兼容细节（macOS WeChat 4.2.1）

### 1. 图片原图定位：不要只信 XML `md5`
在早期的消息解析里，读取 XML 中的 `md5="..."` 属性匹配 `msg/attach/<chat_md5>/<YYYY-MM>/Img/<hex32>.dat` 命中率极低。实测 WeChat 4.x 将真正的 32 位十六进制图片索引键存放在消息表二进制列 `packed_info_data` 中。提取其中 `[0-9a-fA-F]{32}` 再回查 `.dat` 文件，全尺寸原图命中率达到 99.9%，再经 `wechat-mcp` 的 V1/V2 AES+XOR 解码器还原为标准 JPEG/PNG/WEBP/GIF。

### 2. 新版语音封装：`#!OPUS_RAW_V1` 16 字节偏移
WeChat 4.x 历史语音多为 `\x02#!SILK_V3`（由 `pilk` 解为 16 kHz PCM），但近期新增部分语音采用了 `#!OPUS_RAW_V1\x02\x01\x00` 封装——在 13 字节魔数之后额外携带 3 字节版本标志，紧接着才是 `<H` 小端序逐帧长度与 Opus 包载荷。`transcribe_voices.py` 在第 16 字节处切片重组为标准 `OPUS_RAW_V1` 帧流后交由系统 `libopus` 解码，零错误率。

### 3. 自然日完整性算法：`first_daily_midnight()`
如果仅用 `now - 48h` 的消息切片覆盖写入 `daily/YYYY-MM-DD.md`，跨过午夜两天后，“前天”只会剩下 23:45–23:59 的几条消息并把完整归档覆盖成几十字节残片。`drive_sync.py` 通过 `first_daily_midnight()` 严格将提取起点对齐到：
- 至少覆盖「昨天 `00:00`」与「今天」完整自然日；
- 若中间因关机/令牌过期出现上传断档，基于 `state["last_uploaded_at"]` 自动回溯到断档当天的 `00:00`（受 `daily_retention_days` 上限约束），确保恢复后自动补全所有缺漏日期。

### 4. 双视图与全要素原位内联
单独导出语音文件夹或文件索引会让 AI 丢失“谁在什么语境下发了这张图/这段语音”。`unified_export.py` 与 `drive_sync.py` 在渲染对话流时直接根据 `svr_id` / `img_key` / 归一化文件名查询缓存，把 `[语音转写]`、`[图片OCR]`、`[原图: ...]`、`[文件摘要]`、`[转账]` 与 `[合并转发]` 原位拼入原气泡旁；并通过 `safe_session_filename()` 保证每日 `--incremental-days 7` 追更时生成的会话文件名与周日全量完全一致、不会产生重复副本。
