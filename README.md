<div align="center">

# Zhiqiao Skills

**让 AI Agent 30 秒直连 A 股行情、财务、因子库与 AI 投研分析**

支持 **Agent Skills（零依赖 Python CLI）** 与 **原生 MCP Server** 双模式 · 全程公网直连 `api.zhiqiaocaijing.com`

[![Website](https://img.shields.io/badge/Website-zhiqiaoai.com-2563EB?style=flat-square&logo=googlechrome&logoColor=white)](https://www.zhiqiaoai.com)
[![License: MIT](https://img.shields.io/badge/License-MIT-10B981?style=flat-square)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/downloads/)
[![MCP Ready](https://img.shields.io/badge/MCP-Ready-7C3AED?style=flat-square)](mcp-server)

[真实场景](#-真实场景) · [30 秒上手](#-30-秒极速上手) · [能力清单](#-能力清单) · [文档与契约](#-文档与项目结构) · [安全策略](#-安全与许可证)

</div>

---

## ✨ 真实场景

只需用自然语言提问，Agent 即可自动完成目录检索、参数确认与结构化取数：

- 💬 *“查一下宝钢股份（600019）2026-11-13 至 2026-12-10 的日线 OHLC（开盘/最高/最低/收盘）与最新估值（PE_TTM、PB_MRQ）。”*
- 💬 *“智桥因子库里有哪些一级数据大类？帮我列出估值与财务相关分类。”*
- 💬 *“基于最新财报与估值数据，生成一份钢铁龙头基本面对比分析报告。”*

### 返回效果预览

| 交易日期 | 证券代码 | 证券简称 | 开盘价（元） | 最高价（元） | 最低价（元） | 收盘价（元） |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `2026-11-13` | `600019.SH` | 宝钢股份 | `6.05` | `6.19` | `6.01` | `6.18` |
| `2026-11-16` | `600019.SH` | 宝钢股份 | `6.17` | `6.25` | `6.16` | `6.25` |
| `2026-11-17` | `600019.SH` | 宝钢股份 | `6.26` | `6.29` | `6.16` | `6.24` |
| `...` | `...` | *（区间省略）* | `...` | `...` | `...` | `...` |
| `2026-12-10` | `600019.SH` | 宝钢股份 | `6.10` | `6.12` | `6.05` | `6.07` |

- **最新估值**：`PE_TTM = 14.56` · `PB_MRQ = 0.65`

> **说明**：以上为公网接口实测返回片段（`600019.SH` 宝钢股份 `2026-11-13 ~ 2026-12-10` 日线 OHLC 与最新估值，中间区间已省略）。实际返回以接口实时数据为准，不构成投资建议。

---

## ⚡ 30 秒极速上手

### 第一步：注册智桥并获取 API Key

1. 前往 **[智桥官网（www.zhiqiaoai.com）](https://www.zhiqiaoai.com)** 注册或登录账号；
2. 进入 **「我的」→「开发者 / API Key」**（已登录用户也可直达 **[https://www.zhiqiaoai.com/developer/api-keys](https://www.zhiqiaoai.com/developer/api-keys)**）；
3. 点击 **「新建 API Key」**，填写备注名并选择权限——可直接点击 **「Skill / MCP 推荐」**（一次精准配齐公开工具所需权限，推荐）或 **「一键全选」**（也支持「仅只读（不扣算力）」「量化投研」预设或按需勾选），选择有效期后点击 **「创建」**；
4. 生成的完整密钥（以 `sk-` 开头）**仅显示一次**，关闭弹窗后无法找回，请立即点击 **「复制」** 并在下一步加密保存，再点击「我已保存」。

---

### 第二步：一行命令弹出小窗口加密保存 Key（零明文落盘）

克隆仓库后，在终端运行一行命令即可弹出本地小窗口粘贴保存 API Key——底层自动调用系统原生加密存储（**Windows DPAPI / macOS Keychain / Linux Secret Service**），**全程零明文落盘**：

```bash
git clone https://github.com/Intellinex-zhiqiao/zhiqiao-skills.git
cd zhiqiao-skills

# 桌面环境：弹出小窗口加密保存 API Key（推荐）
python3 setup_key.py

# 无桌面 / SSH / 容器环境：使用终端隐藏输入模式
python3 setup_key.py --cli
# 或直接通过内置 CLI 登录：
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py login --cli
```

> **凭据管理命令**：支持 `key-status` 查看配置状态（仅展示脱敏掩码与存储后端，绝不输出明文）与 `logout` 一键清除本地加密凭据：
> ```bash
> python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py key-status
> python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py logout
> ```
> **环境变量优先覆盖**：读取顺序为 `ZHIQIAO_API_KEY`（兼容 `ZHIQIAO_OPEN_API_KEY`）> 本机加密凭据库；CI 或多账号场景仍可直接 `export ZHIQIAO_API_KEY=sk-...` 覆盖。

---

### 方式 A：Claude Code / OpenClaw（Agent Skill · 零第三方依赖）

将 `skills/zhiqiao-skills/` 加载到支持 Agent Skills 的客户端，仅靠 Python 3 标准库即可运行，**无需 `pip install`**（完成上方第二步保存 Key 后，无需再手动配置环境变量）：

```bash
# 1. 免费查询可用算力余额与月度额度
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py balance

# 2. 免费按中文关键词搜索因子库指标 id6（如收盘价）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py list-catalog --keyword 收盘价 --limit 20

# 3. 收费接口默认仅预览参数与计费说明（不会扣费）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py extract-data --query "宝钢股份近5个交易日收盘价"

# 4. 确认后追加 --confirm 正式执行（自动附带唯一 Idempotency-Key）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py extract-data --query "宝钢股份近5个交易日收盘价" --confirm

# 5. 使用 list-catalog 查到的真实 16 位 id6 批量取数（如收盘价 30c51cfd8cc2fe09、上证50 PE_TTM 3c37a33fc7959e45）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py query-data --ids 30c51cfd8cc2fe09,3c37a33fc7959e45 --start 2025-01-02 --end 2025-01-10 --codes 600519.SH,000016.SH --confirm

# 6. 免费一键导出已有 AI 研报为 PDF / DOCX / Markdown（0 额外算力）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py export-report --report-id <report_id> --format pdf --output ./report.pdf

# 7. 免费查看策略详情与历史回测摘要 / 详情（含总收益、最大回撤、Sharpe）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py load-strategy --id501 <id501>
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py backtest-history --page 1 --page-size 20
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py backtest-detail --task-id <task_id>

# 8. 公开因子 IC/IR 与分层收益检验（如 PE_TTM 93ef8d17f897e561；预留 5 算力，失败/取消扣 0）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py factor-icir --factor-id6 93ef8d17f897e561 --start-date 2025-01-01 --end-date 2025-06-30 --confirm
```

> 宿主机已挂载 `zhiqiao-open-mcp` 时会自动优先走 MCP 工具；未挂载时无缝回退到内置 CLI 脚本。详见 [skills/zhiqiao-skills/SKILL.md](skills/zhiqiao-skills/SKILL.md)。

---

### 方式 B：Cursor / Claude Desktop / Cherry Studio（MCP Server）

安装本地 MCP Server（需 Python 3.10+）：

```bash
cd mcp-server && python -m venv .venv
.venv/bin/python -m pip install -e .    # Windows: .venv\Scripts\python -m pip install -e .
```

完成第二步加密保存 Key 后，MCP JSON 配置**无需写入任何明文环境变量**即可直接运行：

```json
{
  "mcpServers": {
    "zhiqiao-skills": {
      "command": "zhiqiao-open-mcp"
    }
  }
}
```

> **兼容环境变量覆盖**：如需在特定客户端、CI 或多账号场景显式覆盖，仍 100% 兼容在 `env` 中传入 `"ZHIQIAO_API_KEY": "${env:ZHIQIAO_API_KEY}"`（优先级高于本地加密凭据库）。

---

## 🧰 能力清单

当前已上线 **12 个公网核心工具**（默认直连 `https://api.zhiqiaocaijing.com`，鉴权头 `X-Api-Key: sk-...`，同时兼容 `Authorization: Bearer sk-...`）：

| 工具 | 功能说明 | 计费 |
| --- | --- | --- |
| `get_quota_balance` | 查询当前账号剩余算力、月度额度、会员等级与 API Key 额度明细 | 免费 |
| `list_data_catalog` | 查询因子库大类，或按中文 `keyword` / `category` / `stype` 搜索真实 16 位 `id6` 与样例 | 免费 |
| `list_strategies` | 读取当前 API Key 归属用户的策略列表 | 免费 |
| `load_strategy` | 读取当前 API Key 归属用户的单条策略详情（`id501`） | 免费 |
| `list_backtest_history` | 分页查询当前用户的回测历史摘要列表 | 免费 |
| `get_backtest_detail` | 查询单次回测历史详情，同时展示总收益、最大回撤与 Sharpe | 免费 |
| `query_data` | 按真实 16 位 `id6` 批量查询因子库时序（最多 30 天 / 10 指标 / 20 标的） | 按查询规模阶梯扣算力（起步 2 算力，全失败/无效指标 0 行自动退还，扣 0 算力） |
| `extract_data` | 自然语言一步提取结构化数据：原生支持指定标的/多指标取数、**全市场条件筛选**（如「某日涨幅大于 8% 的 A 股」，不受 `query_data` 20 只代码上限限制）及**复杂衍生/组合公式因子现场计算**（如「5 日均线偏离度」「20 日动量」，不限于 `list_data_catalog` 已有单指标） | 按量扣算力（全失败/超时自动退还） |
| `get_extract_detail` | 分页拉取 `extract_data` 返回的大表明细（含全市场筛选与多指标大表） | 免费 |
| `generate_analysis_report` | 创建并轮询 AI 投研分析报告，自动将 `[[CARD:n]]` 转为真实 Markdown 表格，支持一步导出落盘 | 按次扣算力（开启联网搜索按次额外扣费） |
| `export_report` | 将已有分析报告免费导出为 `pdf` / `docx` / `markdown` 本地文件 | 免费（0 额外算力） |
| `run_factor_icir` | 公开微观因子 IC / IR 与分层收益检验（如 `93ef8d17f897e561` PE_TTM），自动轮询进度 | 预留 5 算力，按任务结算（失败或取消自动退还，扣 0 算力） |

> **统一结果与计费回显**：核心调用均在首行返回 `status_summary`（清晰标明「完整完成」「部分完成」或「无可用数据，0 行扣 0 算力」）与 `billing_summary`（`total_quota` / `search_quota` / `search_calls` / `balance_after`）；回测详情强制同时展示总收益、最大回撤与 Sharpe；`run_factor_icir` 排队超时返回 `task_id` 与状态提示，严禁自动重发创建请求。发起回测、策略保存/选股器运行（`strategy:selection:run`）、机器学习模型与自选股目前仍在 OpenAPI 中标记为 `planned`；其中 `strategy:selection:run` 用于生成/持久化结构化策略配置，**不影响直接用 `extract_data` 完成全市场条件筛选与衍生因子取数**（大表可免费用 `get_extract_detail` 分页读取）。

<details>
<summary><b>展开查看：完整 HTTP 路径映射与 CLI 子命令</b></summary>

| MCP 工具 | CLI 子命令 | 公网接口（`https://api.zhiqiaocaijing.com`） | 所需 Scope |
| --- | --- | --- | --- |
| `get_quota_balance` | `balance` | `GET /vip/open/balance` | 任意有效 API Key |
| `list_data_catalog` | `list-catalog` | `GET /quant/data/catalog/` | `data:factor:read` |
| `list_strategies` | `list-strategies` | `POST /quant/listStrategiesBySession/` | `strategy:config:read` |
| `load_strategy` | `load-strategy` | `POST /quant/loadStrategy/` | `strategy:config:read` |
| `list_backtest_history` | `backtest-history` | `POST /quant/backtest/history/list/` | `strategy:backtest:read` |
| `get_backtest_detail` | `backtest-detail` | `POST /quant/backtest/history/detail/` | `strategy:backtest:read` |
| `query_data` | `query-data` | `POST /quant/data/query/` | `data:factor:read` |
| `extract_data` | `extract-data` | `POST /zhiqiaoAgent/api/data/extract` | `data:factor:read` 或 `ai:report:run` |
| `get_extract_detail` | `get-extract-detail` | `GET /zhiqiaoAgent/api/task/{task_id}/extract_detail` | `data:factor:read` / `ai:report:run` / `ai:report:read` |
| `generate_analysis_report` | `generate-report` | `POST /zhiqiaoAgent/api/task/create` + `GET .../status` | `ai:report:run` |
| `export_report` | `export-report` | `GET /zhiqiaoAgent/api/reports/{report_id}` 及 `/pdf`、`/docx` | `ai:report:read` |
| `run_factor_icir` | `factor-icir` | `POST /quant/calIcr/` + `POST /quant/calIcr/progress/` / `/stop/` | `strategy:factor:run` |

</details>

<details>
<summary><b>展开查看：13 项三段式 Scope 最小权限白名单</b></summary>

| Scope | 说明 | 是否扣算力 |
| --- | --- | :---: |
| `strategy:config:read` | 读取策略（默认权限） | 否 |
| `data:factor:read` | 查询因子库数据 | 是 |
| `strategy:selection:run` | 文本选股 | 是 |
| `strategy:backtest:run` | 发起回测 | 是 |
| `strategy:backtest:read` | 读取回测结果 | 否 |
| `ai:report:run` | AI 分析报告 | 是 |
| `ai:report:read` | 读取报告 | 否 |
| `strategy:factor:read` | 读取因子定义 | 否 |
| `strategy:factor:run` | 因子研究（IC / IR） | 是 |
| `ml:model:read` | 读取机器学习模型 | 否 |
| `ml:task:run` | 运行机器学习 | 是 |
| `user:watchlist:read` | 读取自选股 | 否 |
| `user:watchlist:write` | 修改自选股 | 否 |

</details>

---

## 📚 文档与项目结构

- **[docs/quickstart.md](docs/quickstart.md)**：完整安装指南、环境变量优先级与常见错误码速查
- **[skills/zhiqiao-skills/SKILL.md](skills/zhiqiao-skills/SKILL.md)**：Agent 双模式 SOP、12 子命令速查与防重扣规范
- **[openapi/openapi.yaml](openapi/openapi.yaml)**：智桥公网开放 API 契约（OpenAPI 2.0.0）与 13 项 Scope 定义
- **[examples/](examples/)**：curl、Python 与 TypeScript 调用示例
- **[SECURITY.md](SECURITY.md)**：凭据边界、网络约束与漏洞私密上报指引

---

## 🔒 安全与许可证

- **凭据隔离与系统级加密**：优先读取 `ZHIQIAO_API_KEY`（兼容 `ZHIQIAO_OPEN_API_KEY`），未配置时自动从本机系统加密凭据库（Windows DPAPI / macOS Keychain / Linux Secret Service）读取，零明文落盘；严禁命令行传参或写入对话、日志与代码。
- **二次确认与幂等护栏**：所有收费操作默认拒绝执行，需先展示完整参数与计费说明并获用户明确同意后再传 `--confirm` / `require_confirm=true`，并自动附带唯一 `Idempotency-Key` 防重扣。
- **安全漏洞联络**：请勿公开提 Issue，私密上报至 `jakelin@zhiqiaoai.com` 或 GitHub Security Advisories，详见 [SECURITY.md](SECURITY.md)。

<details>
<summary><b>展开查看：本地测试与公开前安全扫描命令</b></summary>

```bash
python -m pytest mcp-server/tests skills/zhiqiao-skills/tests -q
python -m py_compile mcp-server/src/zhiqiao_open_mcp/*.py skills/zhiqiao-skills/scripts/zhiqiao_api.py
python -X utf8 scripts/scan_secrets.py
python -c "import yaml; yaml.safe_load(open('openapi/openapi.yaml', encoding='utf-8'))"
```

</details>

本项目基于 [MIT License](LICENSE) 开源 · 官网：[https://www.zhiqiaoai.com](https://www.zhiqiaoai.com)
