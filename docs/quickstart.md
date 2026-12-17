# 快速开始

> 智桥官网：[https://www.zhiqiaoai.com](https://www.zhiqiaoai.com)

## 1. 获取 API Key 并加密保存

1. 前往 **[智桥官网（www.zhiqiaoai.com）](https://www.zhiqiaoai.com)** 注册或登录，进入 **「我的」→「开发者 / API Key」**（直达 **[https://www.zhiqiaoai.com/developer/api-keys](https://www.zhiqiaoai.com/developer/api-keys)**）。
2. 点击 **「新建 API Key」**，权限区可直接点击 **「Skill / MCP 推荐」**（一次精准配齐公开工具所需权限）或 **「一键全选」**（也支持「仅只读（不扣算力）」「量化投研」预设或按最小权限原则单独勾选），创建后完整密钥（以 `sk-` 开头）**仅显示一次**，关闭弹窗后无法找回，请立即点击「复制」。
3. 克隆仓库并运行一行命令，弹出本地小窗口加密保存 Key（自动调用 Windows DPAPI / macOS Keychain / Linux Secret Service，**零明文落盘**）：

```bash
# 国内免翻墙一键下载完整代码包（解压后直接跑 python3 setup_key.py + zhiqiao_api.py / pip install ./mcp-server）：
curl -fL "https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/zhiqiao-skills.zip" -o zhiqiao-skills.zip && unzip zhiqiao-skills.zip
# 海外或具备 GitHub 网络也可直接克隆最新 main：
git clone https://github.com/Intellinex-zhiqiao/zhiqiao-skills.git
# 注：若仅需国内免翻墙直读文档（无需下载代码包），可直接访问：
# https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/llms.txt
# （同前缀亦支持 README.md、AGENTS.md、SKILL.md、openapi.yaml）
cd zhiqiao-skills

# 桌面环境：弹出小窗口加密保存（推荐）
python3 setup_key.py

# 无桌面 / SSH / 容器环境：终端隐藏输入模式
python3 setup_key.py --cli
# 或使用内置 CLI：
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py login --cli

# 查看凭据状态（仅展示脱敏掩码与存储后端） / 清除本地凭据
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py key-status
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py logout
```

> **环境变量优先覆盖（兼容模式）**：凭据读取顺序为 `ZHIQIAO_API_KEY` > `ZHIQIAO_OPEN_API_KEY` > 本机系统加密凭据库；`ZHIQIAO_BASE_URL`（兼容 `ZHIQIAO_OPEN_BASE_URL`）默认指向 `https://api.zhiqiaocaijing.com`。如需通过 `.env`（复制 `.env.example`）或环境变量显式覆盖，切勿将 `.env` 提交到版本控制，也不要在聊天、日志或命令历史中打印明文 Key。

## 2. 直接调用公网 API（零依赖 Skill 脚本 / 示例）

公网 API 统一基址：

```text
https://api.zhiqiaocaijing.com
```

鉴权方式：默认通过 `X-Api-Key: $ZHIQIAO_API_KEY` 传递（后端同时兼容 `Authorization: Bearer $ZHIQIAO_API_KEY`）。
> **接入方式按能力分流**：只要当前环境具备本机终端 + Python，无论何种客户端均优先克隆/更新最新 `main` 并运行 `python3 setup_key.py`（无桌面 `--cli`）加密存 Key（严禁在聊天框贴明文 Key）+ CLI/MCP 接入；仅纯网页无终端环境才走 HTTPS POST。
收费接口建议带唯一 `Idempotency-Key`（1~80 位字母、数字及 `._:-`）以支持幂等重试、防止重复扣费。

推荐优先使用零第三方依赖的 Skill 直调脚本 `skills/zhiqiao-skills/scripts/zhiqiao_api.py`（仅用 Python 3 标准库）：

```bash
# 1. 免费查算力余额
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py balance

# 2. 免费按中文关键词搜索指标真实 16 位 id6
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py list-catalog --keyword 收盘价 --limit 20

# 3. 用真实 id6 批量查数（如收盘价 30c51cfd8cc2fe09、上证50 PE_TTM 3c37a33fc7959e45）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py query-data --ids 30c51cfd8cc2fe09,3c37a33fc7959e45 --start 2025-01-02 --end 2025-01-10 --codes 600519.SH,000016.SH --confirm

# 4. 自然语言一步取数（大表可免费用 export-extract-csv 导出全量 CSV，最多 10,000 行）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py extract-data --query "贵州茅台近5个交易日收盘价"
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py export-extract-csv --task-id <task_id> --output ./extract.csv

# 5. 调用智桥金融投研智能体分身（轻量快查用 --speed-mode fast --no-search；深度研报用 --speed-mode normal --enable-search）
# 未传 --conversation-id 时自动生成 conv_<16hex> 并顶层回传供下轮续聊（追问历史报告需含 ai:report:read 权限）；CLI 保留 generate-report / report-status 兼容别名
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py ask --query "分析白酒板块估值" --speed-mode normal --export-format pdf --output-path ./report.pdf --confirm
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py agent-status --task-id <task_id>
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py list-reports --limit 20
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py export-report --report-id <report_id> --format docx --output ./report.docx

# 6. 免费读取策略详情与回测历史列表 / 详情（含总收益、最大回撤、Sharpe，支持 --detail-level summary|full）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py load-strategy --id501 <id501> --detail-level summary
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py backtest-history --page 1 --page-size 20
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py backtest-detail --task-id <task_id> --detail-level summary

# 7. 公开微观因子 IC/IR 与分层收益检验（如 PE_TTM 93ef8d17f897e561；预留 5 算力，失败/取消扣 0；支持异步查进度与取消退费）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py factor-icir --factor-id6 93ef8d17f897e561 --start-date 2025-01-01 --end-date 2025-06-30 --confirm
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py factor-icir-progress --task-id <task_id> --detail-level summary
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py stop-factor-icir --task-id <task_id>
```

也可直接运行 `examples/curl/extract-data.sh`、`examples/curl/list-strategies.sh`、`examples/curl/list-backtest-history.sh`、`examples/python/quickstart.py` 或 `examples/typescript/quickstart.ts`。

## 3. 安装与配置 MCP Server

需要 Python 3.10 及以上版本：

```bash
cd mcp-server
python -m venv .venv
# Linux / macOS:
.venv/bin/python -m pip install -e ".[test]"
# Windows (PowerShell):
# .venv\Scripts\python -m pip install -e ".[test]"
```

当前注册的 17 个 MCP 工具（10 只读免费 + 3 非只读幂等 + 4 收费非幂等）：

| 工具 | 公网路径 | 计费 |
|------|------|------|
| `get_quota_balance` | `GET /vip/open/balance` | 否（免费查询剩余算力、月度额度与 API Key 额度） |
| `list_data_catalog` | `GET /quant/data/catalog/` | 否（支持 `keyword` / `category` / `stype` / `limit` 检索真实 `id6`） |
| `list_strategies` | `POST /quant/listStrategiesBySession/` | 否 |
| `load_strategy` | `POST /quant/loadStrategy/` | 否（按 `id501` 读取本人策略详情，支持 `detail_level="summary"\|"full"`） |
| `list_backtest_history` | `POST /quant/backtest/history/list/` | 否（分页读取本人回测历史摘要） |
| `get_backtest_detail` | `POST /quant/backtest/history/detail/` | 否（按 `task_id` 读取回测详情，支持 `detail_level="summary"\|"full"`，始终展示总收益、最大回撤与 Sharpe） |
| `query_data` | `POST /quant/data/query/` | 是（按查询规模阶梯扣算力，起步 2 算力，全失败/无效指标 0 行自动退还，扣 0 算力；支持 `max_rows_preview`） |
| `extract_data` | `POST /zhiqiaoAgent/api/data/extract` | 是（阶梯扣算力：基础 1 算力含 200 行×5 列，超出每 +500 行 +1、每 +5 列 +1，封顶 20 算力；0 行或失败扣 0；MCP 模式自动发送进度保活） |
| `get_extract_detail` | `GET /zhiqiaoAgent/api/task/{task_id}/extract_detail` | 否（大表免费分页，0 算力） |
| `export_extract_csv` | `GET /zhiqiaoAgent/api/task/{task_id}/extract_detail/export?format=csv` | 否（免费流式导出全量 CSV 至本地，最多 10,000 行，仅预览前 20 行防撑爆上下文，0 算力） |
| `ask_zhiqiao_agent` | `POST /zhiqiaoAgent/api/task/create` + `GET /zhiqiaoAgent/api/task/{task_id}/status` | 是（智桥金融投研智能体分身：轻量快查推荐 `speed_mode="fast", enable_search=False`，深度研报推荐 `speed_mode="normal", enable_search=True` 且联网搜索按次额外扣费；未传 `conversation_id` 自动生成 `conv_<16hex>` 并顶层回传续聊，返回精简 `execution_summary`；支持 `wait=False`、`include_full_text` 及一步导出；追问历史报告需 `ai:report:read`） |
| `get_agent_task_status` | `GET /zhiqiaoAgent/api/task/{task_id}/status` | 否（按 `task_id` 查询智桥金融投研智能体分身任务状态、终态展表结果与精简 `execution_summary`，支持 `include_full_text`） |
| `list_reports` | `GET /zhiqiaoAgent/api/reports` | 否（免费查询当前用户的历史报告精简摘要列表，默认 `limit=20`，支持 `1..200`，不塞正文全文） |
| `export_report` | `GET /zhiqiaoAgent/api/reports/{report_id}` 及 `/pdf`、`/docx` | 否（0 额外算力，独立后置免费导出 `pdf` / `docx` / `markdown`） |
| `run_factor_icir` | `POST /quant/calIcr/` + `POST /quant/calIcr/progress/` | 是（预留 5 算力，按任务结算；失败或取消扣 0；支持 `wait=False` 与 `detail_level="summary"\|"full"`；超时返回 `task_id`，严禁重发创建） |
| `get_factor_icir_progress` | `POST /quant/calIcr/progress/` | 否（按 `task_id` 查进度与终态核心指标，支持 `detail_level="summary"\|"full"`） |
| `stop_factor_icir` | `POST /quant/calIcr/stop/` | 否（按 `task_id` 取消任务并退还全部预留算力，扣 0 算力） |

> 每次核心调用均在首行返回统一 `status_summary`（完整完成 / 部分完成 / 无可用数据 0 行扣 0 算力）与 `billing_summary`（`total_quota` / `search_quota` / `search_calls` / `balance_after`），调用收费工具前可先免费调用 `get_quota_balance` 核对余额。
> - **智桥金融投研智能体分身（续聊 + 轻重两档 + `execution_summary`）**：`ask_zhiqiao_agent` 涵盖多步研究、个股/行业/盘面归因、财务估值体检、全市场多步筛选归因、历史报告追问、策略与回测解读及深度研报；未传 `conversation_id` 时自动生成 `conv_<16hex>` 并在顶层回传 `conversation_id`，下轮携带即可续聊（追问历史报告需 API Key 含 `ai:report:read` 权限）；轻量快查/追问用 `speed_mode="fast", enable_search=False`，深度研报/全网溯源用 `speed_mode="normal", enable_search=True`；`ask_zhiqiao_agent` 与 `get_agent_task_status` 顶层均返回精简 `execution_summary`（命中分析类型、可用导出 `report_id`、缺失项/局限说明、早退 0 算力说明）。数据查询与因子 IC/IR 保持无状态。
> - **异步与超时恢复**：`ask_zhiqiao_agent` 与 `run_factor_icir` 支持 `wait=False` 异步创建；轮询超时返回结构化 `task_id`，严禁重发创建，请用 `get_agent_task_status` / `get_factor_icir_progress` 续查或用 `stop_factor_icir` 取消退费。
> - **上下文精简**：回测/ICIR/策略默认 `detail_level="summary"` 保留核心评估指标；`query_data` 支持 `max_rows_preview`；`list_reports` 仅返精简摘要不塞全文；研报导出落盘默认返回前 3000 字预览（传 `include_full_text=true` 返回完整正文）。

在支持 MCP 的客户端中配置 stdio 命令（完成第 1 步加密保存 Key 后，**无需填写明文环境变量**即可直接运行）：

```json
{
  "command": "zhiqiao-open-mcp"
}
```

> 如需在特定客户端或 CI 中显式覆盖，仍 100% 兼容在 `env` 中传入 `"ZHIQIAO_API_KEY": "${env:ZHIQIAO_API_KEY}"`。

0 算力自检与常规低消耗取数（1~3 算力）默认直接执行不打断；首次本机安装/存 Key 或预计高算力消耗（如深度智能体/大表批量取数）前请先向用户确认，如需仅预览参数与计费说明可随时传 `dry_run=true`（兼容 `require_confirm=false`）。

## 4. 本地验证

```bash
cd mcp-server
python -m pytest -q
python -m py_compile src/zhiqiao_open_mcp/*.py
cd ..
python -X utf8 scripts/scan_secrets.py
python -c "import yaml; yaml.safe_load(open('openapi/openapi.yaml', encoding='utf-8'))"
```

## 常见错误分类

客户端已将 AI 服务（`/zhiqiaoAgent`）与量化服务（`/quant`）的错误体统一归类为 `ApiError.category`：

- `401 invalid`：Key 缺失、格式错误、无效、过期、冻结或已吊销；请检查环境变量，切勿回显明文 Key。
- `403 scope_denied`：缺少所需三段式 Scope；请在控制台按最小权限重新签发 Key。
- `403 ip_denied`：来源 IP 不在白名单内。
- `403 route_not_allowed`：该接口未向 API Key 开放。
- `403 forbidden`：资源归属不匹配或无权访问该任务/明细（非 Scope 问题，请检查 `task_id` 是否属于当前用户）。
- `422 validation_error`：请求参数校验失败，错误信息包含具体字段与原因。
- `402 quota_insufficient`（含 `quota_code=4001`）：算力余额不足；停止调用，请补充算力后再试。
- `429 rate_limited`：触发分钟限流、日配额或并发上限；遵循 `Retry-After` 退避重试。
- `503 upstream_unavailable`：上游校验或算力服务暂不可用（严格 fail-closed）；稍后重试。
