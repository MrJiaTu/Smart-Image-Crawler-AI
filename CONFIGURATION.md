# 配置指南

## 配置文件说明

本项目使用环境变量进行配置。请按以下步骤进行设置：

### 1. 创建配置文件

首先，复制配置模板文件：

```bash
cp config_example.env config.env
```

### 2. 配置 API 密钥

编辑 `config.env` 文件，填入您的 API 密钥：

- **Unsplash Access Key**: 访问 [Unsplash Developers](https://unsplash.com/developers) 申请
- **Pexels API Key**: 访问 [Pexels API](https://www.pexels.com/api/) 申请
- **其他 LLM API 密钥**: 根据需要配置相应的 API 服务

### 3. 重要提醒

⚠️ **安全警告**: 
- `config.env` 文件包含敏感的 API 密钥，请勿将其提交到版本控制系统
- 该文件已被添加到 `.gitignore` 中，不会被 Git 跟踪
- `config_example.env` 是模板文件，不包含敏感信息，可以安全地提交到版本控制

### 4. 配置选项说明

配置文件包含以下主要部分：

- **平台 API 配置**: Unsplash 和 Pexels 的 API 密钥及参数
- **LLM API 配置**: 各种语言模型 API 的密钥和参数
- **系统配置**: 输出目录、下载数量、质量阈值等参数

#### 下载数量

下载数量须为正整数。程序按以下顺序确定目标。

1. 指定 `--total-images N` 时，使用命令行总量。同一任务续爬时保留该上限，可再次传参覆盖。需求变更后重新计算。
2. 需求理解报告的 JSON 中有 `requirements.total_images` 时，使用文档总量。前两种方式都将总量作为上限，平均分给各分类。例如总量 5 张、2 个分类时，分别分配 3 张和 2 张。
3. 文档只提供 `requirements.per_category` 时，每类采用该数量，总目标等于它乘以分类数。
4. 均未指定时，每类目标取 `IMAGES_PER_CATEGORY` 与 `TOTAL_IMAGES` 除以分类数并向上取整后的较大值。按模板配置，3 个分类各需 150 张，合计 450 张。若要总共收集 300 张，请使用 `--total-images 300`。

`IMAGES_PER_KEYWORD` 限制单个关键词在一批内的下载量，命令行 `--batch-size` 可覆盖此值。分类只差 1 张时，本批最多补 1 张。

#### 搜索配额与抽检队列

启用多个平台时，程序在有配额且能立即搜索的平台之间轮流分配关键词。遇到限流时，每页搜索最多发送 3 次请求，含首次请求。若重试或等待配额恢复需要超过 120 秒，程序会结束本次搜索并保留冷却时间。正常的请求间隔不受这个上限影响。`EVAL_MAX_RETRIES` 仅用于图片审核。

下载下一批图片时，视觉模型可以同时抽检已下载的图片。`REVIEW_QUEUE_CAPACITY=32` 表示最多容纳 32 张样本，含正在审核的图片。例如 `EVAL_MAX_CONCURRENT=4` 时，若已有 4 张在审核、28 张在等待，下载端会等到有空位再继续。将 `REVIEW_QUEUE_CAPACITY` 设为 `1` 可让下载和抽检串行执行。

每轮反馈前，程序会等本轮抽检完成。停止任务时，已发出的审核请求会结束并保存结果。继续同一任务时，程序先补齐未开始的抽检，再计算关键词评分。控制台的“待完成抽检”还包括当前批次尚未入队或结果尚未写入的样本，因此可能暂时高于队列容量。

#### 低分图片与审核失败

只有有效评分低于 `MIN_QUALITY_SCORE` 的图片才进入低分处理队列。队列达到 `PENDING_REVIEW_FLUSH_THRESHOLD` 或下载循环结束时，程序按下表处理。

| `AUTO_DELETE` | `ENABLE_QUARANTINE` | 文件处理方式 |
|---|---|---|
| `false` | `true` | 默认移入 `OUTPUT_DIR/.quarantine/`，可手动找回，隔离图片不计入分类进度 |
| `false` | `false` | 在网页中勾选并提交后删除。设置 `ENABLE_WEB_UI=false` 时保留原图 |
| `true` | 任意 | **永久删除**。即使关闭网页或开启隔离，此选项仍生效 |

隔离或删除后，历史评分仍用于关键词统计。`EVAL_MAX_RETRIES=2` 表示视觉模型请求超时或返回无效评分时，最多额外尝试两次。若请求最终失败或返回的评分无效，程序将保留原图，并从关键词评分统计中排除该次审核。

### 5. 数据存储后端（JSON / SQLite 开关）

所有爬虫持久化数据（下载进度、已下载 ID、评估结果、知识库、实时指令、参考图元数据）通过 `config.env` 中的开关选择存储后端：

| 配置项 | 说明 |
| --- | --- |
| `STORAGE_BACKEND` | `json`：历史文件布局（`.crawler_progress.json` / `.pexels_progress.json` / `knowledge_base/*.json` 等），简单直观，但文件会随下载量增长变得非常大，且每次保存都整体重写文件（产生 `.tmp`）；`sqlite`：单数据库文件 + WAL 日志，海量 ID 存于带索引的表中，推荐长时间大批量爬取使用 |
| `STORAGE_SQLITE_FILE` | SQLite 数据库文件路径，留空则使用 `OUTPUT_DIR/crawler_data.db` |

保存审核结果时，SQLite 只更新本批新增或变更的记录，JSON 仍保存完整快照。

**数据迁移（仅支持 JSON → SQLite 单向）：**

1. 将 `STORAGE_BACKEND` 改为 `sqlite`，首次启动时自动完成迁移（幂等，可重复启动），原 JSON 文件保留不动作为历史记录；
2. 如果在 sqlite 停用期间手工修改过 JSON 文件，可强制重新导入：
   ```bash
   python migrate_storage.py to-sqlite --force
   ```
3. 查看当前后端与数据统计：
   ```bash
   python migrate_storage.py status
   ```
4. 数据库体积膨胀后可回收磁盘空间：
   ```bash
   python migrate_storage.py vacuum
   ```

⚠️ **注意**：不支持从 SQLite 反向迁移回 JSON。切换到 `sqlite` 后请持续使用该后端，不要改回 `json`（否则读到的是切换前的过期 JSON 文件）。

**大表自动拆分**：sqlite 后端会把 `crawler_progress` 中的大字段自动拆分到专用表（迭代效果快照、分类已下载 ID、关键词映射等），文档行只保留少量元数据，避免每次保存进度时重写上百 MB 的数据；历史库存量数据会在首次启动时自动完成拆分。可用 `python tool/db_inspector.py tables` 查看各表行数。