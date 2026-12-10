# Changelog

本文件遵循 Keep a Changelog 的结构；官方仓库见 [Intellinex-zhiqiao/zhiqiao-skills](https://github.com/Intellinex-zhiqiao/zhiqiao-skills)。

## [Unreleased]

- **公网直连对齐**：默认基址切换为 `https://api.zhiqiaocaijing.com`，默认鉴权头切换为 `X-Api-Key: sk-...`（兼容 `Authorization: Bearer sk-...`），前缀校验放宽为 `sk-`，环境变量支持 `ZHIQIAO_API_KEY` / `ZHIQIAO_BASE_URL`（向下兼容 `ZHIQIAO_OPEN_*`）。
- **新增旗舰工具**：新增 `extract_data`（`POST /zhiqiaoAgent/api/data/extract`）与 `get_extract_detail`（`GET /zhiqiaoAgent/api/task/{task_id}/extract_detail`），支持自然语言一步取结构化数据与大表免费分页。
- **路由与 Scope 全面归一**：MCP 工具对齐公网真实路径（`list_data_catalog`、`list_strategies`、`query_data`、`generate_analysis_report`）；OpenAPI 全面迁移至 13 项三段式 Scope（含 `ml:model:read` 读取机器学习模型、`ml:task:run` 运行机器学习）。
- **错误体与轮询增强**：兼容 AI 服务（`/zhiqiaoAgent`）的 `detail`/`error` 与量化服务（`/quant`）的 `statusCode`/`data.error` 错误体，统一归一化 `invalid` / `scope_denied` / `ip_denied` / `route_not_allowed` / `forbidden` / `validation_error` / `quota_insufficient` / `rate_limited` / `upstream_unavailable`；异步轮询兼容 `task_id` 与 `job_id`。
- **升级为 `zhiqiao-skills` 双模式套件**：Skill 目录迁至 `skills/zhiqiao-skills/`，新增零第三方依赖 Python 标准库直调脚本 `skills/zhiqiao-skills/scripts/zhiqiao_api.py`（覆盖 6 个已上线公网接口、默认拒付 `--confirm` 确认门、`Idempotency-Key` 幂等、HTTPS 校验与 Windows UTF-8 护栏），并保留 `zhiqiao-open-mcp` 包名与 CLI 兼容；`SECURITY.md` 公开安全联络邮箱更新为 `jakelin@zhiqiaoai.com`；许可证采用 MIT License，完善敏感信息与合规词扫描规则。

## [0.1.0] - 2026-07-17

### Added

- 初始 OpenAPI 契约、Python MCP Server、Agent Skill、调用示例与安全扫描。
