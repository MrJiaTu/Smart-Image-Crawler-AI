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

根据您的需求调整这些配置值。

### 5. 数据存储后端（JSON / SQLite 开关）

所有爬虫持久化数据（下载进度、已下载 ID、评估结果、知识库、实时指令、参考图元数据）通过 `config.env` 中的开关选择存储后端：

| 配置项 | 说明 |
| --- | --- |
| `STORAGE_BACKEND` | `json`：历史文件布局（`.crawler_progress.json` / `.pexels_progress.json` / `knowledge_base/*.json` 等），简单直观，但文件会随下载量增长变得非常大，且每次保存都整体重写文件（产生 `.tmp`）；`sqlite`：单数据库文件 + WAL 日志，海量 ID 存于带索引的表中，推荐长时间大批量爬取使用 |
| `STORAGE_SQLITE_FILE` | SQLite 数据库文件路径，留空则使用 `OUTPUT_DIR/crawler_data.db` |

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