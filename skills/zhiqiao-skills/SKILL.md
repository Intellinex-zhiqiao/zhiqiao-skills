---
name: zhiqiao-skills
description: 通过智桥开放技能（优先 MCP `zhiqiao-open-mcp`，无 MCP 时零依赖执行 `scripts/zhiqiao_api.py`）直连公网 API 提取结构化金融数据、查询因子目录与策略列表、并生成 AI 投研分析报告。用户需要获取行情/财务/因子数据或量化分析时使用。
---

# 智桥开放技能（zhiqiao-skills）

## 双模式执行策略

1. **优先 MCP 模式**：若宿主机已挂载 `zhiqiao-open-mcp`（工具名 `extract_data`、`get_extract_detail`、`list_data_catalog`、`list_strategies`、`query_data`、`generate_analysis_report`），优先直接调用 MCP 工具。
2. **零依赖脚本回退模式**：若宿主机未配置 MCP，直接执行本技能内置的 Python 3 标准库脚本（零第三方依赖、跨平台 UTF-8 JSON 输出）：
   ```bash
   python3 scripts/zhiqiao_api.py <subcommand> [options]
   ```

公网基址统一为 `https://api.zhiqiaocaijing.com`（支持 `ZHIQIAO_BASE_URL` / `ZHIQIAO_OPEN_BASE_URL`，强制 HTTPS，仅 `localhost` / `127.0.0.1` 测试允许 HTTP）。

## 标准作业流程（SOP）

1. **先查免费目录 / 列表**：需要了解因子大类或已有策略时，先调用免费接口 `list-catalog` / `list-strategies`（不扣算力）。
2. **展示参数与费用**：准备调用收费接口（`extract-data` / `query-data` / `generate-report`）前，可先不带 `--confirm` 试跑获取结构化确认提示，或直接向用户展示完整请求参数、所需 Scope 与计费说明（如全失败自动释放）。
3. **用户明确确认后再执行**：仅在用户针对本次参数明确同意后，才追加 `--confirm`（MCP 模式传 `require_confirm=true`）发起真实请求；严禁凭历史授权或模糊回复代用户确认。
4. **大表免费翻页与长任务防重扣**：
   - `extract-data` 返回 `has_more=true` 时，用返回的 `task_id`、`item_key` 调用免费接口 `get-extract-detail` 分页拉取。
   - `generate-report` 轮询超时时脚本返回 `status="timeout"` 与 `task_id`；**严禁自动重发创建请求**，应凭 `task_id` 查询原任务进度或询问用户是否继续等待。

## 6 个已上线公网子命令速查

| CLI 子命令（MCP 工具） | 接口 | 计费 | 所需 Scope | 常用参数示例 |
|---|---|---|---|---|
| `list-catalog` (`list_data_catalog`) | `GET /quant/data/catalog/` | 免费 | `data:factor:read` | `python3 scripts/zhiqiao_api.py list-catalog` |
| `list-strategies` (`list_strategies`) | `POST /quant/listStrategiesBySession/` | 免费 | `strategy:config:read` | `python3 scripts/zhiqiao_api.py list-strategies` |
| `query-data` (`query_data`) | `POST /quant/data/query/` | 收费（按查询规模阶梯扣算力，起步 2 算力，全失败自动退还） | `data:factor:read` | `python3 scripts/zhiqiao_api.py query-data --ids close,pe_ttm --start 2025-01-02 --end 2025-01-10 --codes 600519.SH --confirm` |
| `extract-data` (`extract_data`) | `POST /zhiqiaoAgent/api/data/extract` | 收费（扣算力，全失败释放） | `data:factor:read` 或 `ai:report:run` | `python3 scripts/zhiqiao_api.py extract-data --query "贵州茅台近5个交易日收盘价" --confirm` |
| `get-extract-detail` (`get_extract_detail`) | `GET /zhiqiaoAgent/api/task/{task_id}/extract_detail` | 免费 | `data:factor:read` / `ai:report:run` / `ai:report:read` | `python3 scripts/zhiqiao_api.py get-extract-detail --task-id <id> --item-key <key> --page 2 --page-size 50` |
| `generate-report` (`generate_analysis_report`) | `POST /zhiqiaoAgent/api/task/create` + `GET /zhiqiaoAgent/api/task/{task_id}/status` | 收费（扣算力） | `ai:report:run` | `python3 scripts/zhiqiao_api.py generate-report --query "分析白酒板块估值" --speed-mode normal --confirm` |

- `query-data` 单次区间（含首尾）最多 30 天、`ids` 最多 10 个、`codes` 最多 20 个。
- `generate-report` 支持 `--speed-mode normal|fast`、`--enable-search` / `--no-search`、`--poll-interval`、`--timeout`、`--no-wait`。
- 文本选股、回测、因子 IC/IR 研究、机器学习模型与自选股目前在 OpenAPI 中标记为 `planned`，不注册为工具或子命令，不得假装可用。

完整公网契约见 [openapi/openapi.yaml](../../openapi/openapi.yaml)，安全边界见 [SECURITY.md](../../SECURITY.md)，智桥官网见 [https://www.zhiqiaoai.com](https://www.zhiqiaoai.com)，官方仓库见 `https://github.com/Intellinex-zhiqiao/zhiqiao-skills`。

## API Key 与网络边界

- API Key 以 `sk-` 开头（可前往 [智桥官网](https://www.zhiqiaoai.com) 登录后创建），仅从 `ZHIQIAO_API_KEY`（兼容 `ZHIQIAO_OPEN_API_KEY`）环境变量读取；**禁止通过命令行参数传入明文 Key**（脚本不提供 `--api-key` 参数）。
- 默认发送 `X-Api-Key: sk-...`（设置 `ZHIQIAO_AUTH_SCHEME=bearer` 可切换为 `Authorization: Bearer sk-...`）。
- 禁止把 API Key 写入对话、提示词、工具参数、文件、错误信息或日志。
- 禁止索取、保存或转发用户主站 JWT 与验证码。

## 幂等与错误处理

- 收费请求自动附带唯一 `Idempotency-Key`（支持 `--idempotency-key` 覆盖）；网络重试时复用同一个 `Idempotency-Key` 与同一请求体。
- `401 invalid`：停止调用，提示检查环境变量或重新签发 Key；绝不回显明文。
- `402 quota_insufficient`：算力不足，立即停止并告知用户。
- `403 scope_denied` / `ip_denied` / `route_not_allowed` / `forbidden`：按具体类别区分处理（缺 Scope 时提示所需三段式 Scope，归属拒绝 `forbidden` 时核对 `task_id` 而非重建 Key）。
- `422 validation_error`：参数校验失败，按返回字段修正后重试。
- `429 rate_limited`：按 `retry_after` 退避重试，达上限后停止。
- `503 upstream_unavailable` / `5xx server_error` / `timeout`：上游暂不可用或超时，稍后重试；异步创建超时严禁重发创建请求。

## 合规与引用

- 返回中的缺失区间（`missing`）与失败项（`failed`）需如实向用户说明，不编造数据。
- 保留接口返回的事实与来源，区分事实、计算结果与推断；涉及投资判断时明确说明不构成投资建议。
