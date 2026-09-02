# Smart Image Crawler AI

AI 驱动的图片批量采集与质量评估系统：给它一份中文需求文档，它自己解析分类、扩展英文搜索关键词、从 Unsplash / Pexels 并发下载、用多模态大模型抽样审核图片质量、依据反馈循环不断优化搜索策略，并支持百万级图片的断点续爬与运行中人工指挥。

An AI-powered image crawler that reads a requirement document, expands search keywords with LLMs, downloads from Unsplash/Pexels, reviews image quality with a vision model, and keeps improving its search strategy over iterations — with resumable, quota-aware long runs.

- 中文说明见下文，English overview 在文末
- 配置项完整清单：[CONFIGURATION.md](CONFIGURATION.md) 与 [config_example.env](config_example.env)（每项都有注释）

---

## 目录

- [核心能力](#核心能力)
- [工作流程](#工作流程)
- [快速开始](#快速开始)
- [命令行参数](#命令行参数)
- [关键配置](#关键配置)
- [数据存放位置](#数据存放位置)
- [人工介入通道](#人工介入通道)
- [断点续爬与需求变更](#断点续爬与需求变更)
- [项目结构](#项目结构)
- [维护脚本](#维护脚本)
- [常见问题](#常见问题)
- [English Overview](#english-overview)
- [License](#license)

---

## 核心能力

| 能力 | 说明 |
|---|---|
| 需求文档理解 | 解析 `docs/` 下的 `.txt` / `.md` / `.doc` / `.docx`，抽取分类与审核标准；超长文档自动分块解析再合并 |
| 参考图驱动 | 把样张放进 `docs/` 即可：视觉模型分析主体/场景/风格/色调，转成搜索关键词与需求描述 |
| 需求理解人工确认 | 解析后生成"需求理解报告"并暂停等待你审核，可改写需求、直接编辑 JSON 结果、或修改审核标准 |
| 关键词扩展与调度 | LLM 按分类缺口扩展英文关键词；自适应策略（探索 / 扩展 / 深挖）+ 关键词好坏记账（知识库） |
| 多平台并发下载 | Unsplash（支持多 key 轮转）、Pexels；请求间隔、并发数、每小时配额、图片尺寸均可配 |
| 全局去重 | 已下载 photo ID 账本跨分类/跨关键词/跨重启共享，磁盘计数与账本双轨校准，杜绝重复下载 |
| 质量审核 | 按 `SAMPLE_RATIO` 分层随机抽样，视觉模型打分（0–10）+ 结构化评语；低于 `MIN_QUALITY_SCORE` 的图片自动清理，未能清理的进网页复核列表人工删除 |
| 反馈闭环 | 每轮统计关键词命中/重复率，标记 poor 关键词、驱动下一轮换词 |
| 断点续爬 | 进度、关键词、分类计数、审核标准、已下载 ID 全部持久化；重启自动恢复并按磁盘真实文件数校准 |
| 运行中人工指挥 | 常驻 Web 控制台，用自然语言下指令（改标准、加/删关键词、暂停某类、全部审核、停止等） |
| 双存储后端 | JSON 文件（可读）或 SQLite（单文件 + WAL + 索引表，推荐长任务）；JSON → SQLite 自动幂等迁移 |

## 工作流程

```
docs/ 需求文档(.txt/.md/.doc/.docx + 参考图)
        │  Step 1  LLM 理解需求 → 需求理解报告 → 人工确认(可选改写)
        ▼
   分类 + 审核标准 + 初始关键词
        │  Step 2  迭代下载（按分类缺口排优先级，全局 ID 去重）
        ▼
   OUTPUT_DIR/<分类>/<photo_id>.jpg
        │  Step 3  抽样质量评估 → 低质进删除队列 → 网页/自动删除
        ▼
   Step 4  反馈循环：关键词效果记账 → 淘汰 poor → 为缺口分类扩展新关键词
        ▼
   Step 5  达到 TOTAL_IMAGES / 所有分类达标 / MAX_ITERATIONS / 手动停止
        ▼
   OUTPUT_DIR/final_report.txt + log/pic_agent_YYYYMMDD.log
```

## 快速开始

**环境要求**：Python 3.12+（`pyproject.toml` 声明 `>=3.12`）。

```bash
# 1. 克隆
git clone https://github.com/MrJiaTu/Smart-Image-Crawler-AI.git
cd Smart-Image-Crawler-AI

# 2. 虚拟环境 + 依赖
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt  # 或：uv sync

# 3. 配置（config.env 含密钥，已被 .gitignore 忽略，切勿提交）
cp config_example.env config.env
# 编辑 config.env：至少填 UNSPLASH_ACCESS_KEY / PEXELS_API_KEY 之一，
# 以及 DEFAULT_KEYWORD_MODEL / DEFAULT_EVALUATION_MODEL 对应的密钥

# 4. 放入需求文档（docs/ 目录会自动创建）
#    例：分类清单、数量要求、分辨率要求、风格要求；可附参考图

# 5. 开跑
python main.py
```

首次解析文档后，程序会打印需求理解报告路径并暂停：

- 按 **回车** → 采用报告里（你编辑过的）结果；
- 输入 **skip** → 直接采用 LLM 原始解析结果；
- 也可在 Web 控制台的"需求理解审核"卡片里提交（非交互终端且无 Web 界面时自动 skip）。

## 命令行参数

```bash
python main.py [options]

  --resume            继续上一次任务（等价于自动检测到进度后的续爬）
  --total-images N    覆盖目标总量 TOTAL_IMAGES
  --output-dir DIR    覆盖图片输出目录 OUTPUT_DIR
  --docs-dir DIR      覆盖需求文档目录 DOCS_DIR
  --batch-size N      覆盖批量下载大小
  --help              显示帮助
```

## 关键配置

完整清单见 [config_example.env](config_example.env)（每项都有注释）与 [CONFIGURATION.md](CONFIGURATION.md)，这里只列最常动的：

| 配置项 | 作用 | 默认值 |
|---|---|---|
| `OUTPUT_DIR` | 图片与数据库存放目录 | `./image_downloads` |
| `DOCS_DIR` | 需求文档目录 | `./docs` |
| `ENABLED_PLATFORMS` | `unsplash` / `pexels`（别名 `pixel`）/ `unsplash,pexels` / `all` | `all` |
| `TOTAL_IMAGES` | 目标总量（所有分类达标后才检查它） | `300` |
| `IMAGES_PER_CATEGORY` | 每个分类目标数 | `150` |
| `IMAGES_PER_KEYWORD` | 单个关键词目标下载量 | `50` |
| `SAMPLE_RATIO` | 质量评估抽样比例（`0.1` = 10%） | `0.1` |
| `MIN_QUALITY_SCORE` | 保留分数线（0–10） | `6.0` |
| `MAX_ITERATIONS` | 最大迭代轮数 | `100` |
| `DUPLICATE_RATE_THRESHOLD` | 关键词重复率红线（触发换词） | `0.5` |
| `ENABLE_FULL_REVIEW` | 是否允许"全部审核 / 分类全量审核"指令（大库极慢，默认关） | `false` |
| `ENABLE_WEB_UI` | 前端总开关：`false` = 完全无人值守（低质图片留在磁盘人工处理） | `true` |
| `ENABLE_LIVE_CONSOLE` / `LIVE_CONSOLE_PORT` | 常驻控制台及其端口 | `true` / `5000` |
| `STORAGE_BACKEND` | `json` 或 `sqlite`（长任务推荐 `sqlite`） | `json` |
| `STORAGE_SQLITE_FILE` | 数据库文件路径，留空 = `OUTPUT_DIR/crawler_data.db` | 空 |
| `DEFAULT_KEYWORD_MODEL` | 关键词扩展模型：`doubao` / `deepseek` | `deepseek` |
| `DEFAULT_EVALUATION_MODEL` | 图片审核模型：`lmstudio`（本地）/ `doubao`（多模态），不可用自动互切 | `lmstudio` |
| `EVAL_MAX_PIXELS` / `EVAL_MAX_CONCURRENT` / `EVAL_MAX_TOKENS` | 审核前缩边长、并发数、输出上限（太小会导致 JSON 截断） | `1800` / `4` / `1500` |
| `PEXELS_MAX_REQUESTS_PER_HOUR` | Pexels 每小时搜索配额（官方 200，建议留余量 190） | `190` |
| `UNSPLASH_ACCESS_KEY` | 支持逗号分隔多个 key 自动轮转以提升吞吐 | — |

## 数据存放位置

```
OUTPUT_DIR/
├── <分类名>/<photo_id>.jpg      下载的图片按需求分类归档
├── .evaluations/                评估结果与审核标准历史
├── .references/                 参考图池（人工标记的评分锚点）
├── crawler_data.db              STORAGE_BACKEND=sqlite 时的单文件数据库
├── final_report.txt             结束时的统计报告
└── .crawler_progress.json 等    STORAGE_BACKEND=json 时的进度/账本文件
log/pic_agent_YYYYMMDD.log       运行日志（按天）
knowledge_base/                  json 后端下的知识库/记忆库镜像（运行时数据）
```

`.evaluations` / `.references` 等以点开头的目录不会被扫描成分类；数据库文件即使落在 `OUTPUT_DIR` 内也会被去重工具显式排除。

## 人工介入通道

1. **需求理解审核**（Step 1 之后）：报告含"零、人工需求理解 / 一、LLM 理解结果 / 二、审核标准"三节，改写任意一节并提交即可生效，无需改代码。
2. **实时控制台** `http://127.0.0.1:<LIVE_CONSOLE_PORT>`：下载运行中用自然语言下指令，例如
   - "审核标准改成：只要无人主体的黑白照片"
   - "给花卉图片加关键词 cherry blossom"、"删掉分类 old"
   - "暂停街景图片下载"、"恢复街景图片下载"、"建筑图片目标改成 5000"
   - "全部审核"（需 `ENABLE_FULL_REVIEW=true`，完成后自动回到抽样）
   - "停止"
3. **低质图片网页复核**：评分低于 `MIN_QUALITY_SCORE` 的图片先进待审队列（累计到 `PENDING_REVIEW_FLUSH_THRESHOLD` 或迭代结束时触发处理）：处理时先自动删除分数低于阈值的，未能自动清理的（分数最低的至多 50 张）在网页上勾选删除，网页端口为 `LIVE_CONSOLE_PORT + 1`（避开控制台端口）。`ENABLE_WEB_UI=false` 或未装 Flask 时跳过网页环节，这些图片**留在磁盘不删**，由你事后处理。

## 断点续爬与需求变更

- **续爬**：进度、关键词、分类计数、审核标准、已下载 ID 随每轮保存；`Ctrl+C` 中断也会落盘，重启自动恢复，并按磁盘真实文件数重新校准计数（防止账本虚高导致误判"已达标"）。
- **需求变更检测**：启动时对 `DOCS_DIR` 的文件名/大小/修改时间取指纹。指纹变了 → 判定为新任务，清空上一任务绑定态（分类、关键词、计数、审核标准、迭代号），**但保留已下载 ID 账本**，因此旧图不会被重复下载。日志会先回显旧进度再做判断，属正常顺序。
- **幽灵分类自动清理**：若某分类既无磁盘图片、又无自身关键词、却仍持有下载账本（历史上从残留目录吸收而来的分类），续爬时会被自动下架，避免它永远占着最高下载优先级、白烧平台配额；其 ID 账本仍保留。可用 `python tool/prune_ghost_categories.py scan` 检查。

## 项目结构

| 模块 | 职责 |
|---|---|
| `main.py` / `main_controller.py` | 入口与总编排（解析→下载→审核→反馈→报告的迭代闭环） |
| `document_parser.py` | 需求文档读取（含 `.docx` 与参考图）、分块解析、需求理解报告 |
| `prompt_manager.py` + `prompts.json` | 提示词模板集中管理（外置，可改可不改代码） |
| `llm_client.py` | 各模型客户端与路由：DeepSeek / Doubao / LM Studio，文本与多模态分流、并发与降级 |
| `keyword_manager.py` | 关键词分类映射、分类级扩展、自适应选择策略 |
| `id_collector.py` / `progress_manager.py` | 已下载 ID 扫描与账本、进度持久化与查询（分类目标、缺口、优先级排序） |
| `storage.py` | 存储后端抽象（json / sqlite），大字段自动拆表 |
| `base_downloader.py` / `platform_downloaders.py` / `unsplash_downloader.py` / `pexels_downloader.py` | 下载基类（限速、配额、并发）与各平台实现 |
| `image_evaluator.py` / `review_orchestrator.py` / `web_reviewer.py` | 质量评估、审核编排、网页人工复核 |
| `knowledge_base.py` / `feedback_loop.py` | 知识库与记忆库、关键词效果分析与策略反馈 |
| `reference_pool.py` | 人工批准的参考图池，作为评分锚点 |
| `live_channel.py` / `live_console.py` / `live_directive.py` | 指令收件箱、常驻 Web 控制台、自然语言指令 → 结构化动作 |
| `config.py` / `logger_config.py` / `json_utils.py` | 配置加载、日志、原子写 JSON |

## 维护脚本

```bash
python migrate_storage.py status              # 查看当前后端与数据统计
python migrate_storage.py to-sqlite --force   # JSON 数据强制重新导入 SQLite（仅单向）
python migrate_storage.py vacuum              # 回收数据库磁盘空间

python tool/db_inspector.py tables            # 表与行数
python tool/db_inspector.py data documents --limit 5
python tool/db_inspector.py query 'SELECT platform, COUNT(*) FROM downloaded_ids GROUP BY platform'
python tool/db_inspector.py watch --interval 5     # 实时面板

python tool/dedup_images.py scan              # 本地重复 ID 统计（只读）
python tool/dedup_images.py clean --apply     # 每个 ID 保留一份（数据库归属优先，否则留最大文件）

python tool/prune_ghost_categories.py scan    # 进度文档里的幽灵分类体检
python tool/prune_ghost_categories.py clean --apply

python merge_pexels_progress.py --dry-run     # 合并历史 Pexels 进度文件（一次性工具）
```

## 常见问题

- **一轮只下到几十张就换词？** 正常：Pexels/Unsplash 的搜索接口有每小时配额，重复率高说明该关键词枯竭，反馈循环会自动换。想加速就加 key（Unsplash 支持逗号分隔轮转）或调 `IMAGES_PER_KEYWORD`。
- **想做一次性全量审核？** `ENABLE_FULL_REVIEW=true` 后在控制台说"全部审核"，或只审核某个分类。默认关闭，因为几十万张的库全量审核极慢。
- **想要全自动无人值守？** `ENABLE_WEB_UI=false`：不启动任何网页，需求理解直接采用 LLM 原始结果；低于 `MIN_QUALITY_SCORE` 的图片仍会被自动删除，但未能自动清理的那批会一直留在磁盘，需事后自己审（或适当调低 `MIN_QUALITY_SCORE` 放宽保留标准）。
- **本地图片重复了怎么办？** `tool/dedup_images.py`（数据库归属优先，默认 dry-run）。
- **切到 sqlite 还能切回 json 吗？** 不能，迁移仅支持 JSON → SQLite 单向；改回 json 会读到切换前的过期文件。
- **Windows 控制台中文/编码报错？** 日志按天写入 `log/pic_agent_YYYYMMDD.log`（UTF-8），以文件为准。

---

## English Overview

**Smart Image Crawler AI** turns a plain requirement document (Chinese or English, `.txt` / `.md` / `.doc` / `.docx`, optionally with reference images) into a self-optimising image collection pipeline:

1. An LLM extracts categories, seed keywords and a review standard from the document; a human can correct the understanding report before the run.
2. Keywords are expanded per category and scheduled by gap size; images are downloaded concurrently from Unsplash and Pexels under per-platform rate and hourly-quota limits.
3. A global downloaded-ID ledger (shared across categories, keywords and restarts) prevents duplicate downloads; counts are recalibrated against the files actually on disk.
4. A vision model scores a `SAMPLE_RATIO` sample per keyword; images below `MIN_QUALITY_SCORE` are queued for deletion, optionally after manual review in the browser.
5. A feedback loop records keyword effectiveness, retires poor keywords and generates new ones until targets or `MAX_ITERATIONS` are reached.

Everything is persisted, so an interrupted crawl resumes where it stopped; a changed requirement document starts a fresh task while keeping the ID ledger. A resident web console accepts natural-language directives (change the criteria, add/remove keywords, pause a category, set a target, review everything, stop) while downloads are running. Persistence is switchable between plain JSON files and a single SQLite database (auto-migrated, one-way).

```bash
pip install -r requirements.txt
cp config_example.env config.env    # add your API keys (never committed)
python main.py                      # drop a requirement doc into docs/ first
```

See the Chinese sections above for the configuration table, data layout and maintenance scripts; [CONFIGURATION.md](CONFIGURATION.md) lists every option.

## License

MIT — see [LICENSE](LICENSE).
