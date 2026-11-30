# ai-assistant 知识星球爬虫技术文档 (Spider)

> 爬虫层完整技术文档: 架构 / 配置 / 反检测 / 数据仓库对接 / 每日定时抓取 / 实测接入
> 对应 PRD: F4 研报一致性校验 (M4) 的数据采集端
> 更新时间: 2026-11-30
> 关联文档: `PRD.md`, `data_process.md` (数据层)

> **历史文档**（2026-11-30 核对）：反检测与抓取协议部分仍有效；调度时刻、运行入口与命令以
> [AGENTS.md](../../AGENTS.md) 第 3 节和代码为准，本文与之冲突处已顺手改正。

---

## 目录

- [1. 整体架构](#1-整体架构)
- [2. 核心模块](#2-核心模块)
- [3. 配置](#3-配置)
- [4. 反检测机制](#4-反检测机制)
- [5. 数据仓库对接 (SQLite → PG)](#5-数据仓库对接-sqlite--pg)
- [6. 研报文本提取](#6-研报文本提取)
- [7. 每日定时抓取](#7-每日定时抓取)
- [8. 运行爬虫 (CLI / API)](#8-运行爬虫-cli--api)
- [9. API 接口](#9-api-接口)
- [10. 实测接入情况](#10-实测接入情况)
- [11. 已修复的 Bug 清单](#11-已修复的-bug-清单)
- [12. 运维与常见问题](#12-运维与常见问题)
- [13. 与 F4 研报校验的衔接](#13-与-f4-研报校验的衔接)
- [14. 下一步计划](#14-下一步计划)
- [附录: 关键文件速查](#附录-关键文件速查)

---

## 1. 整体架构

```
┌──────────────────────────────────────────────────────────────────┐
│ 知识星球 (api.zsxq.com)                                           │
│   /v2/groups/{gid}/topics     话题列表 (正文/附件/评论)            │
│   /v2/topics/{tid}/comments   评论                                 │
│   /v2/groups/{gid}/files      群文件列表 (研报 PDF/MP3)            │
│   /v2/files/{fid}/download_url  文件下载直链                       │
└──────────────┬───────────────────────────────────────────────────┘
               │ tools/zsxq (反检测: 随机 UA / 延迟 / 长休眠)
┌──────────────▼───────────────────────────────────────────────────┐
│ 本地 SQLite (output/{group_id}/)                                  │
│   topics_{gid}.db    topics / comments / users / topic_files      │
│   files_{gid}.db     files (群文件索引) + collection_log           │
│   downloads/         已下载的原始文件 (PDF/MP3)                    │
└──────────────┬───────────────────────────────────────────────────┘
               │ scripts/sync_zxsq_to_pg.py (断点续传 + 幂等)
┌──────────────▼───────────────────────────────────────────────────┐
│ PostgreSQL: fin schema                                            │
│   fin.report_meta      研报元数据 + 提取文本 (F4 校验数据源)        │
│   fin.report_forecast  研报预测抽取 (M4 待做)                      │
│   fin.report_sync_meta 同步水位线 (last_topic_id / last_file_id)   │
│   (v_report_ready 视图已删 2026-10-11, 零消费; 等价直查 report_meta) │
└───────────────────────────────────────────────────────────────────┘
```

数据流约定:
- **爬取层** 只写入本地 SQLite（原始、可重放），**不直接写 PG**
- **同步层** 负责 SQLite → PG 的增量迁移（幂等、断点续传）
- **PG 研报库** 是 F4 研报校验 / F5 报告生成的数据源

## 2. 核心模块

| 模块 | 路径 | 职责 |
|------|------|------|
| 话题爬虫 | `tools/zsxq/crawler.py` | 话题/评论爬取 (latest/historical/incremental) |
| 文件下载器 | `tools/zsxq/downloader.py` | 群文件列表收集 + 文件下载 (含强制间隔) |
| 反检测 | `tools/zsxq/anti_detect.py` | 随机 UA / 请求头 / 延迟 / 长休眠 |
| 话题库 | `storage/sqlite/topics.py` | topics/comments/users/topic_files 表 |
| 文件库 | `storage/sqlite/files.py` | files 表 + collection_log + 状态流转 |
| 文本清洗 | `utils/helpers.py::strip_zsxq_tags` | `<e type="web" href="...">` 富文本清理 |
| 文本提取 | `tools/finance/report_extractor.py` | PDF/DOCX/TXT/MD → 纯文本 |
| 同步脚本 | `scripts/sync_zxsq_to_pg.py` | SQLite → PG 研报库迁移 |
| 每日抓取 | `scripts/daily_fetch_zxsq.py` | 定时任务入口 (爬话题 + 收集 + 下载 + 同步) |
| 账号管理 | `storage/sqlite/account.py` | Cookie 账号 (accounts.db, 支持多账号/群组绑定) |

## 3. 配置

`.env` (`config.yaml` 不存密钥):

```env
# 知识星球 (可选, 也可用 accounts.db 管理多个账号)
ZSXQ_COOKIE=你的cookie
ZSXQ_GROUP_ID=your-group-id
```

**Cookie 获取**: 登录 wx.zsxq.com → DevTools → Network → 任意请求 → Cookie。

**多账号**: 用 `POST /accounts` 或 CLI 菜单 8 添加，群组可绑定账号（`group_account_map` 表）。

默认采集群组由本地 `ZSXQ_GROUP_ID` 指定。

## 4. 反检测机制

**设计目标**: 模拟正常用户操作，避免触发知识星球风控（封号风险极高）。

| 机制 | 参数 | 说明 |
|------|------|------|
| User-Agent 轮换 | 5 个浏览器 UA | 随机选择 (Chrome/Firefox/Edge) |
| 请求间隔 | 普通 2-5s, 历史 3-7s | `random.uniform` 抖动 |
| 长休眠 | 每 15 页 60-120 秒 | 模拟人类暂停 |
| 文件下载间隔 | 60-120 秒/个 | 强制（防高频下载） |
| 长休眠 (下载后) | 60-120 秒 | 大文件下载后暂停 |
| 请求头完整化 | Cookie + X-Request-Id + Sec-Ch-Ua 等 | 模拟真实浏览器 |
| 可中断 | 支持停止信号 | 长休眠可被中断 |
| 请求闸 | 401 / 403 即全部暂停 | `tools/zsxq/pause.py`；所有进程共用 `output/zsxq-paused.json` |

**请求闸（2026-11-30）**: 爬虫和下载器的会话都经过 `ZSXQSession`。发请求前先看有没有暂停，有就不发；收到 401 或 403 立即记下暂停并写一条警告。定时采集、全天下载和接口上的手动操作读到暂停都直接返回，不重试、不把文件记成失败。恢复有三种方式：`.env` 里的 cookie 换了（文件里只存 cookie 的摘要）、`--pause --until` 给的时间到了、或执行 `python -m workflows.reports.fetch --resume`。当天 cookie 失效后各入口的重试叠加，账号被封 7 天，这一条由此而来。

**自定义间隔** (调试用，默认禁止):
```python
crawler.set_custom_intervals(crawl_interval_min=2.0, crawl_interval_max=3.0)
```

**风险红线**: 单次历史爬取建议 ≤ 100 页; 单次下载建议 ≤ 20 个文件; Cookie 失效由请求闸自动停止。**勿擅自调小间隔，避免封号。**

## 5. 数据仓库对接 (SQLite → PG)

### 5.1 本地 SQLite (output/{group_id}/)

**topics_{gid}.db** (话题库):
```sql
CREATE TABLE topics        (topic_id PK, group_id, type, title, create_time,
                            digested, sticky, likes_count, comments_count,
                            reading_count, text, imported_at);
CREATE TABLE comments      (comment_id PK, topic_id, owner_user_id, parent_comment_id,
                            text, create_time, likes_count);
CREATE TABLE users         (user_id PK, name, alias, avatar_url, location, description);
CREATE TABLE topic_files   (file_id PK, topic_id, name, size, file_type,
                            download_url, create_time, download_status, local_path);
```

**files_{gid}.db** (群文件库):
```sql
CREATE TABLE files         (file_id PK, topic_id, name, size, hash,
                            download_count, create_time, download_status,
                            local_path, download_time);
CREATE TABLE collection_log(id PK, start_time, end_time, total_files, new_files, status);
```

### 5.2 PG 研报表 (fin schema)

```sql
CREATE TABLE fin.report_meta (
    report_id SERIAL PK,
    topic_id BIGINT,                   -- 知识星球话题ID
    file_id BIGINT,                    -- 知识星球文件ID
    ts_code VARCHAR(16),               -- 标的股票 (F4 抽取后填充)
    title VARCHAR(256),
    author VARCHAR(64), org_name VARCHAR(64),
    publish_date DATE,
    report_type VARCHAR(16),           -- deep/comment/weekly
    source VARCHAR(32),                -- zsxq / zsxq_topic / zsxq_file / upload
    file_path TEXT,                    -- 本地文件路径
    file_name VARCHAR(256), file_size BIGINT,
    content_text TEXT,                 -- 提取的文本
    content_chars INTEGER,             -- 文本长度 (质量检查)
    extraction_status VARCHAR(16),     -- pending / extracted / failed
    created_at TIMESTAMP
);
CREATE TABLE fin.report_forecast (...); -- M4 研报预测抽取 (待做)
CREATE TABLE fin.report_sync_meta (...); -- 同步水位线
```

### 5.3 同步链路 (scripts/sync_zxsq_to_pg.py)

三条数据通道（按需执行，幂等）:

| 通道 | 源 | 触发条件 | source |
|------|-----|---------|--------|
| `_sync_topics` | topics 表 | 话题正文 (长文研报) | `zsxq_topic` |
| `_sync_files` | topic_files 表 | 话题内附件 (研报 PDF) | `zsxq` |
| `_sync_group_files` | files 表 | 群文件列表 (独立研报文件) | `zsxq_file` |

**幂等保证**:
- 同步前查 `fin.report_meta` 是否已存在 (`source + topic_id` 或 `file_id`)
- `fin.report_sync_meta` 记录水位 (`last_topic_id` / `last_file_id` / `group_file_id_{gid}`)
- 水位按**实际最大主键**推进 (非累加), 防止边界死循环

**准入过滤**:
- 正文 < 30 字的短内容 (追问/闲聊) 自动跳过
- `<e type="web" href="...">` 富文本标签同步前清洗
- 话题附件未下载时降级用话题文本 (`pending` 状态)

**手动同步**:
```bash
# Use a specific group.
.venv/Scripts/python.exe -m workflows.reports.sync --group YOUR_GROUP_ID

# Use the configured group.
.venv/Scripts/python.exe -m workflows.reports.sync

# Limit the batch size.
.venv/Scripts/python.exe -m workflows.reports.sync --limit 50
```

## 6. 研报文本提取

`tools/finance/report_extractor.py` 统一处理各类研报文件:

| 格式 | 提取方式 | 依赖 |
|------|---------|------|
| PDF | PyMuPDF (fitz) → pdfplumber → pypdf 降级链 | fitz 已装 |
| DOCX | python-docx → zipfile 解析 document.xml 降级 | 可选 |
| TXT/MD | utf-8 / gbk 自动探测 | 内置 |

**使用**:
```python
from tools.finance.report_extractor import get_extractor
text = get_extractor().extract("path/to/report.pdf")
```

**扫描版 PDF 的处理**:
- 抽样的研报 PDF 为**扫描图片版** (16 页 fitz 提取文本为空)
- 当前策略: **用关联话题文本 (核心观点全文) 作为研报正文**, PDF 附件作为原始文件保存
- OCR 支持 (PaddleOCR) 未引入 (依赖较重, 后续按需加)

## 7. 每日定时抓取

### 7.1 后端调度器 (生产环境, 推荐)

`workflows/reports/scheduler.py` 是随 FastAPI 后端常驻的 **asyncio 定时任务**, 无需额外 cron/schtasks:

- **调度时点**: 默认每天北京时间 **0 点与 12 点** 各跑一轮 (`config.yaml` → `zsxq_schedule.run_hours`, 可改)
- 启动补跑: 重启后检查最近一轮的回执, 未完成则补跑一轮
- **全天下载**: `ZSXQDownloadScheduler` 每轮只取一个: 有文件时隔随机 `zsxq.download_interval_min_sec`–`max_sec` (默认 180–300 秒) 下载一篇, 到期的失败重试优先, 其次是最新的待下载文件。它与轮次共用 `report-round.lock`, 轮次运行期间让行; 失败后的等待逐次翻倍 (上限 1 小时); 本地没有待下载文件时读一次最新一页文件清单 (1 次请求), 仍没有就 `zsxq.idle_poll_sec` (默认 3600 秒) 后再看
- 每轮流程: 爬话题 → 收集文件清单 → 把文件已被替换的完成记录标回失败 → 补齐入库。轮次本身不下载, 所有下载由全天下载器完成 (`python -m workflows.reports.fetch --max-fetch N` 手动运行时除外)
- 幂等: 话题/文件按 ID 查重, PG 同步断点续传, LLM 提取按 analysis_status

调度器每轮复用 `daily_fetch_zxsq.run_once`:

```
爬最新话题 (研报核心观点) → 收集文件列表 (增量) → 下载文件 (限N个) → 同步PG研报库
```

### 7.2 手动运行

```bash
# Fetch one file per round (the default; --max-fetch N takes more).
.venv/Scripts/python.exe -m workflows.reports.fetch

# Check today's new files.
.venv/Scripts/python.exe -m workflows.reports.fetch --check

# Skip downloads.
.venv/Scripts/python.exe - <<'PY'
from core.config import get_config
from workflows.reports.fetch import run_once
run_once(get_config().zsxq_group_id, max_fetch=0)
PY
```

### 7.3 外部定时 (备选: 不用后端常驻时)

**Windows schtasks** (按需设定时段, 如 6/12/18/24):

```bat
schtasks /Create /TN "ZSXQ_0600" /SC DAILY /ST 06:00 /TR "C:\path\.venv\Scripts\python.exe C:\path\jobs\daily_fetch_zxsq.py --max-fetch 10"
schtasks /Create /TN "ZSXQ_1200" /SC DAILY /ST 12:00 /TR "... 同上 ..."
schtasks /Create /TN "ZSXQ_1800" /SC DAILY /ST 18:00 /TR "... 同上 ..."
schtasks /Create /TN "ZSXQ_2400" /SC DAILY /ST 00:00 /TR "... 同上 ..."
```

**Linux cron**:
```cron
0 6,12,18,0 * * * cd /path/ai-assistant && .venv/bin/python -m workflows.reports.fetch --max-fetch 10 >> logs/daily_fetch.log 2>&1
```

### 单次运行容量估算

| 操作 | 耗时 | 限制 |
|------|------|------|
| 爬 20 条话题 | ~1-2 分钟 | 反检测间隔 |
| 收集 10 页文件列表 | ~1-3 分钟 | 反检测间隔 |
| 下载 10 个文件 | ~10-25 分钟 | 每文件 60-120 秒间隔 |
| 全天下载 | 每天至多约 288–480 个 | 相邻两轮间隔随机 180–300 秒, 每轮一个; 没有文件时每小时 1 次清单请求 |
| 同步 PG | <1 秒 | 幂等 |

调度现为每日 00:00 与 12:00 各触发一轮抓取与收清单（`workflows/reports/scheduler.py`，可经 config.yaml `zsxq_schedule` 调整），
下载由全天下载器每轮进行一篇，有文件时隔随机 180–300 秒，没有文件时每小时查看一次最新列表（2026-11-30 定）。

## 8. 运行爬虫 (CLI / API)

### 方式一: CLI (单轮)

```bash
.venv/Scripts/python.exe -m workflows.reports.fetch            # 收清单并下载 (默认至多 10 个文件)
.venv/Scripts/python.exe -m workflows.reports.fetch --check    # 只看当天新增文件
```

（旧的交互式菜单 `cli.interactive` 已移除。）

### 方式二: API (后台任务)

```bash
uvicorn app:app --port 9001
```

## 9. API 接口

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/crawl/latest` | 爬最新话题 `{"group_id","per_page"}` |
| POST | `/crawl/historical` | 爬历史 `{"group_id","pages","per_page"}` |
| POST | `/crawl/incremental` | 增量爬取 |
| GET | `/crawl/status` | 后台任务状态 |
| POST | `/files/collect` | 收集文件列表 |
| POST | `/files/download` | 下载文件 (限1个, 强制间隔) |
| POST | `/files/download-topic-files` | 下载话题附件 |
| POST | `/crawl/sync-reports` | 后台同步研报库 |
| GET | `/stats/{group_id}` | 本地话题库统计 |
| GET | `/reports` | 研报列表 `?source=&status=&limit=` |
| GET | `/reports/{id}` | 研报详情 `?include_text=true` 带全文 |
| POST | `/reports/upload` | 手动上传研报 `{"ts_code","title","content_text"}` |
| GET | `/health` | 健康检查 |

**示例**:
```bash
curl "http://localhost:9001/reports?source=zsxq_file&limit=5"
curl "http://localhost:9001/reports/207?include_text=true"
curl -X POST "http://localhost:9001/crawl/latest" -H "Content-Type: application/json" -d '{"group_id":"YOUR_GROUP_ID","per_page":20}'
```

## 10. 实测接入情况

以下是两类研报来源的验证记录。

### 附件型研报来源

| 指标 | 数值 |
|------|------|
| 文件列表 | 100 (今天新增 94) |
| 已下载 | 2 个 PDF (7.8MB / 10.9MB, 验证链路) |
| 话题文本 | 20 条 (每条 300-1500 字核心观点) |
| 研报机构 | 美银/高盛/摩根大通/野村/巴克莱/伯恩斯坦/德意志银行 |

**内容形态**: 每天批量推送**外资券商研报**（英文原版 PDF + 中文译文 PDF + MP3 音频，三件套同 topic）。

**关键发现**:
- 文件 JSON 字段为 `file_id` 而非 `id`（已修复下载器）
- 研报 PDF 为**扫描版无文本层**（fitz 提取为空），正文以关联话题文本为主
- 两个文件通道（topic_files / files）并存，幂等去重
- 多个文件共享同一 topic 时，该 topic 无正文（纯附件说明）

### 话题型研报来源

| 指标 | 状态 |
|------|------|
| 访问 | 已验证 |
| 内容 | 申万/TMT 行业研报、公司点评、周观点 |
| 接入 | 待抓取 (按需运行 `daily_fetch_zxsq.py --group YOUR_GROUP_ID`) |

**内容形态**: 行业/个股研报话题（含申万消费/TMT、良信股份等公司点评），正文在话题文本中。无独立文件列表 API 访问，走 `zsxq_topic` 通道。

> 两个群组定时任务可分别配置 (不同 group_id)。

## 11. 已修复的 Bug 清单

| # | Bug | 文件 | 影响 | 修复 |
|---|-----|------|------|------|
| 1 | 文件字段用 `get('id')` 而非 `get('file_id')` | `tools/zsxq/downloader.py` | 文件 ID 全为 None，无法下载 | 改兼容 `file_id` 或 `id` |
| 2 | `FilesDatabase` 缺 `commit()` 方法 | `storage/sqlite/files.py` | 收集文件列表首次崩溃 | 补 `commit()` |
| 3 | `download_pending` 硬编码 `max_files=1` | `tools/zsxq/downloader.py` | 覆盖传入参数，一天只下1个 | 解除限制（上限 20） |
| 4 | `daily_fetch_zxsq.py` 文件末 `"""` 注释含 `C:\Users` | `scripts/daily_fetch_zxsq.py` | 启动即 SyntaxError | 改 `#` 注释 |
| 5 | 下载文件名与库中路径不一致 | `tools/zsxq/downloader.py` | `local_path` 存原始名但磁盘存 sanitize 名 | 同步时按 sanitize 路径兜底 |
| 6 | 同步水位按 `total` 累加 | `scripts/sync_zxsq_to_pg.py` | 有 `continue` 跳过时会死循环 | 按实际最大主键推进 |
| 7 | 话题附件不入库 | `storage/sqlite/topics.py` | 话题 JSON 里的 `talk.files` 丢失 | 新增 `topic_files` 表 + `import_topic_files` |
| 8 | 短内容/无文本话题误入库 | `scripts/sync_zxsq_to_pg.py` | 70+ 条 `content_chars=0` 垃圾数据 | 准入过滤（正文 ≥30 字） |
| 9 | 扫描件的水印文字层被当成正文 | `tools/pdf/text.py`、`skills/report/document.py`、`tools/finance/report_extractor.py` | 每页只有「知识星球：猫哥的研报圈」的扫描件不进 OCR，分析拿到的全是水印；35 篇被标 `failed`（22 篇）或存了无效分析（13 篇） | 新增 `has_body_text`：忽略跨页重复的行，任一页自有文字不足 100 字即视为无正文，三处入口统一走 OCR |
| 10 | 磁盘文件名只用清洗后的原名 | `tools/zsxq/downloader.py` | 清洗会丢标点，不同附件同名时后下载的覆盖先下载的；27 条记录的磁盘文件已是另一份文档 | 同名但大小不同时存为 `{file_id}_{原名}`；每轮开始把文件已被替换的完成记录重新标失败，由重试重下 |
| 11 | 下载失败 6 次即永久放弃 | `storage/sqlite/files.py`、`tools/zsxq/downloader.py`、`workflows/reports/fetch.py` | 重试先重置为 pending 再排到积压末尾，实际轮不到；失败原因不落日志；60 篇被放弃 | 按时间退避（1 小时起逐次翻倍，7 天封顶）直接重试；失败原因写进记录的 `last_error` 和 `tools.log`；`fail_count` 补进建表语句，旧库自动补列 |

## 12. 运维与常见问题

### Q: Cookie 在哪里配置？
`.env` 中 `ZSXQ_COOKIE=...` 和 `ZSXQ_GROUP_ID=...`。Cookie 从 wx.zsxq.com DevTools 获取，有效期有限，失效后需更新。

### Q: 如何验证 Cookie 有效？
```bash
curl "http://localhost:9001/reports"  # See the group API.
```

### Q: 同步报"话题库不存在"怎么办？
先运行爬虫（CLI/API）产生 `output/{group_id}/topics_{gid}.db`，再跑同步。

### Q: 附件提取失败怎么办？
文件未下载到 `output/{gid}/downloads/`。先跑 `/files/download` 或 CLI 菜单 6。

### Q: 话题附件无 download_url？
附件 JSON 只有 `file` 字段时，`import_topic_files` 会抓 `file.download_url`/`file.url`；实在没有则需从 `get_download_url()` API 补。

### Q: 扫描版 PDF 提取不出文本怎么办？
图片型 PDF（包括文本层里只有水印的）在闲时窗口走视觉 OCR，整册逐页识别，带页码写回正文后自动接续分析。已保存了分析结果但原件没有可读文本的研报，用 `python -m workflows.reports.reanalyze --unread` 预览，加 `--limit N --apply` 重新排队。

### Q: 下载失败的文件还会再试吗？
会。失败后按 1 小时、12 小时、1 天、2 天、4 天、7 天的间隔退避重试，7 天封顶，不再有次数上限；每轮最多重试 3 个。失败记录一直留在 `files` 表里，`last_error` 是最后一次失败的原因：

```sql
SELECT file_id, name, fail_count, last_error, download_time
FROM files WHERE download_status = 'failed' ORDER BY download_time;
```

### Q: 单次运行太慢怎么办？
- `--max-fetch 5` 减少单次下载量
- 反检测间隔是硬约束（防封号），不建议缩短
- 下载大文件（>10MB）会触发长休眠，属正常

### Q: 两个群组的数据混在一起吗？
**不混**。PG 里 `source` 和 `topic_id`/`file_id` 唯一标识来源；SQLite 按群组目录隔离 (`output/{gid}/`)。

### Q: 重复运行会重复入库吗？
**不会**。同步前查 PG 是否已存在，且 `fin.report_sync_meta` 记录水位线。多次运行幂等。

## 13. 与 F4 研报校验的衔接

(原 v_report_ready 视图已删, 等价条件直查 report_meta) 研报校验链路取数:

```sql
SELECT report_id, title, file_path, publish_date FROM fin.report_meta WHERE ts_code = '600519.SH' AND extraction_status = 'extracted' AND content_chars > 0 ORDER BY publish_date DESC;
```

后续 M4: `ReportVerifySkill` 读取 `report_forecast` 预测项 (营收/净利/目标价), 与 `fin.income` / `fin.fina_indicator` 实际值比对计算偏差。

## 14. 下一步计划

### 短期 (M4 前置)
1. **定时任务落地**: 在 Windows schtasks / Linux cron 配置 4 个每日任务
2. **多群组支持**: `daily_fetch_zxsq.py` 支持一次跑多个群组
3. **OCR 支持**: 对扫描版 PDF 做全文提取 (PaddleOCR / RapidOCR)，提升 failed 文件可用率
4. **研报正文结构化**: 从话题文本中提取「标题/机构/日期/核心观点/盈利预测」结构化字段（供 F4 直接消费）

### 中期 (M4)
5. **研报预测抽取**: `fin.report_forecast` 填充（营收/净利/目标价预测，用 LLM + 规则）
6. **研报与财务数据校验**: `ReportVerifySkill` 实现（预测 vs 实际比对）

### 长期
7. **增量优化**: 爬取时按 `end_time` 精确过滤（当前按页数，可能多爬）
8. **质量监控**: 每日抓取成功率 / 失败原因 / 磁盘占用告警
9. **多账号轮询**: 用 accounts.db 实现多 Cookie 轮换（防单账号风控）

---

## 附录: 关键文件速查

| 要改什么 | 文件 |
|---------|------|
| 反检测间隔 | `tools/zsxq/anti_detect.py` |
| 话题爬取逻辑 | `tools/zsxq/crawler.py` |
| 文件下载逻辑 | `tools/zsxq/downloader.py` |
| 话题/附件入库 | `storage/sqlite/topics.py` |
| 群文件入库 | `storage/sqlite/files.py` |
| 富文本清洗 | `utils/helpers.py::strip_zsxq_tags` |
| 文本提取 | `tools/finance/report_extractor.py` |
| SQLite → PG 同步 | `scripts/sync_zxsq_to_pg.py` |
| 每日定时抓取 | `scripts/daily_fetch_zxsq.py` |
| API 端点 | `api/router.py` |
| PG 表结构 | `storage/pg_schema.py` (report_meta / report_forecast) |
