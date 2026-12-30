# Changelog

本文件遵循 Keep a Changelog 的结构；官方仓库见 [Intellinex-zhiqiao/zhiqiao-skills](https://github.com/Intellinex-zhiqiao/zhiqiao-skills)。

## [Unreleased]

### Fixed

- **智能体澄清追问与无报告文件摘要口径修正（MCP & CLI 1:1 对齐）**：当任务返回体包含澄清追问信号（`status` 为 `clarify` / `needs_clarification` / `awaiting_clarification`、顶层 `clarify`、`planner_output.clarify` 或 `context_history` 中的 `clarify` 事件）时，`status_summary` 改为如实提示「需补充信息：需要进一步澄清，尚未生成完整报告」，并在自动导出前精准拦截报错；当 `saved_to_report` 为空且无 `report_id` 时改为提示「任务已返回答复，未保存报告文件」，不再误报「AI 投研分析报告已生成」（含真实 `report_id` 的旧版返回体保持兼容）。

## [0.2.0] - 2026-12-17

### Added & Changed

- **全量 10,000 行 CSV 免费导出（MinIO 流式直出）**：新增 `export_extract_csv`（CLI `export-extract-csv`，`GET /zhiqiaoAgent/api/task/{task_id}/extract_detail/export?format=csv`），0 额外算力流式落盘 UTF-8 BOM CSV，仅向上下文返回前 20 行预览防撑爆。
- **`extract_data` 1A 阶梯计费**：基础 1 算力（含 200 行 × 5 列），超出每 +500 行 +1、每 +5 列 +1，封顶 20 算力；0 行或失败自动退还（扣 0 算力）；分页 `get_extract_detail` 与全量 CSV 导出免费。
- **三层真实限流与 Tushare 分批循环范式**：明确全局 `5 QPS`（按账号 / `user_id`）、在途并发上限（`extract_data` 单实例并发 `4`、排队超 `2s` 返 `429`、单次超时 `54s`；VIP 0~4 在途计费任务并发 `2/2/3/5/8` 路）与单次 `10,000` 行硬上限，提供按交易日分批拉取并落盘拼表范式。
- **国内免翻墙 `open-kit` 文档与一键下载包**：公开 `https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/llms.txt`（同前缀支持 `README.md`、`AGENTS.md`、`SKILL.md`、`openapi.yaml`）及一键完整代码包 `zhiqiao-skills.zip`。
- **24 小时节流、1.5 秒非阻塞版本更新检测**：`llms.txt` 增加 `Kit-Version: 0.2.0`；MCP 进程首次发现新版本时在工具返回中附带 `_update_notice`，CLI 仅向 `stderr` 输出 1 行提醒（绝不污染 `stdout` JSON、绝不静默覆写本地代码，支持 `ZHIQIAO_DISABLE_UPDATE_CHECK=1` 关闭）。
- **`#1 首选 ask_zhiqiao_agent` 与 `extract_data` `NOT FOR / 严禁使用` 边界**：全口径统一默认 `#1 首选 ask_zhiqiao_agent`（头号正例「统计近30日首板进2板概率、次日平均涨幅及上涨概率」），严禁将统计概率/胜率/晋级率/次日平均涨幅/归因/研究结论误路由至 `extract_data`。
- **公网直连对齐**：默认基址切换为 `https://api.zhiqiaocaijing.com`，默认鉴权头切换为 `X-Api-Key: <YOUR_ZHIQIAO_API_KEY>`（兼容 `Authorization: Bearer <YOUR_ZHIQIAO_API_KEY>`），前缀校验放宽为 `sk-`，环境变量支持 `ZHIQIAO_API_KEY` / `ZHIQIAO_BASE_URL`（向下兼容 `ZHIQIAO_OPEN_*`）。
- **新增旗舰工具**：新增 `extract_data`（`POST /zhiqiaoAgent/api/data/extract`）与 `get_extract_detail`（`GET /zhiqiaoAgent/api/task/{task_id}/extract_detail`），支持自然语言一步取结构化数据与大表免费分页。
- **路由与 Scope 全面归一**：MCP 工具对齐公网真实路径（`list_data_catalog`、`list_strategies`、`query_data`、`generate_analysis_report`）；OpenAPI 全面迁移至 13 项三段式 Scope（含 `ml:model:read` 读取机器学习模型、`ml:task:run` 运行机器学习）。
- **错误体与轮询增强**：兼容 AI 服务（`/zhiqiaoAgent`）的 `detail`/`error` 与量化服务（`/quant`）的 `statusCode`/`data.error` 错误体，统一归一化 `invalid` / `scope_denied` / `ip_denied` / `route_not_allowed` / `forbidden` / `validation_error` / `quota_insufficient` / `rate_limited` / `upstream_unavailable`；异步轮询兼容 `task_id` 与 `job_id`。
- **升级至 8 个公网核心能力与研报一键导出**：
  - 新增免费算力查询工具 `get_quota_balance`（CLI `balance`，`GET /vip/open/balance`），返回剩余算力、月度额度、会员等级与 API Key 额度明细。
  - 升级 `list_data_catalog`（CLI `list-catalog`），支持 `--keyword` / `--category` / `--stype` / `--limit` 免费检索公开 16 位指标 `id6`、代码格式与可执行样例；全仓文档清除无效指标别名示例，统一改用已实测真实 `id6`（`30c51cfd8cc2fe09` 收盘价、`3c37a33fc7959e45` 上证50 PE_TTM）。
  - 统一结果首行 `status_summary`（完整完成 / 部分完成 / 无可用数据 0 行扣 0 算力）与 `billing_summary`（`total_quota` / `search_quota` / `search_calls` / `balance_after`），并明示研报联网搜索额外按次扣费说明。
  - `generate_analysis_report` / `generate-report` 完成后自动将正文中的 `[[CARD:n]]` 锚点替换为真实 Markdown 表格，并支持可选 `export_format` + `output_path` 一步免费落盘；新增免费导出工具 `export_report`（CLI `export-report`，支持 `pdf` / `docx` / `markdown` 零额外算力安全落盘）。
- **升级为 `zhiqiao-skills` 双模式套件**：Skill 目录迁至 `skills/zhiqiao-skills/`，新增零第三方依赖 Python 标准库直调脚本 `skills/zhiqiao-skills/scripts/zhiqiao_api.py`（覆盖 8 个已上线公网接口、默认拒付 `--confirm` 确认门、`Idempotency-Key` 幂等、HTTPS 校验与 Windows UTF-8 护栏），并保留 `zhiqiao-open-mcp` 包名与 CLI 兼容；`SECURITY.md` 公开安全联络邮箱更新为 `jakelin@zhiqiaoai.com`；许可证采用 MIT License，完善敏感信息与合规词扫描规则。

## [0.1.0] - 2026-07-17

### Added

- 初始 OpenAPI 契约、Python MCP Server、Agent Skill、调用示例与安全扫描。
