# 智桥开放技能套件（zhiqiao-skills）

> 智桥官网：[https://www.zhiqiaoai.com](https://www.zhiqiaoai.com) · 官方仓库：[https://github.com/Intellinex-zhiqiao/zhiqiao-skills](https://github.com/Intellinex-zhiqiao/zhiqiao-skills)

给 AI Agent 与开发者使用的智桥公网开放技能（Agent Skill）、零依赖 Python 直调脚本、MCP Server、OpenAPI 契约与调用示例。  
所有客户端统一通过公网域名 `https://api.zhiqiaocaijing.com` 发起调用，默认使用 `X-Api-Key: sk-...` 鉴权（同时兼容 `Authorization: Bearer sk-...`），不包含任何内网地址、内部端口、数据库结构或真实凭据。

## 1. 快速开始：10 秒上手 Agent Skill（零第三方依赖）

先前往 [智桥官网](https://www.zhiqiaoai.com) 登录后创建按最小权限勾选的 `sk-` API Key；克隆本仓库并将 `skills/zhiqiao-skills/` 载入支持 Agent Skills 规范的客户端（如 Claude Code、Cursor、Codex、OpenClaw 等），无需 `pip install` 任何第三方依赖，仅凭 Python 3 标准库即可直接调用 6 个已上线公网接口：

```bash
git clone https://github.com/Intellinex-zhiqiao/zhiqiao-skills.git
cd zhiqiao-skills
export ZHIQIAO_API_KEY=sk-REPLACE_ME

# 1) 免费查询因子库一级大类目录
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py list-catalog

# 2) 收费接口默认先预览参数与计费说明（不发请求）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py extract-data --query "贵州茅台近5个交易日收盘价"

# 3) 用户明确确认后追加 --confirm 执行（自动附带唯一 Idempotency-Key）
python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py extract-data --query "贵州茅台近5个交易日收盘价" --confirm
```

- 宿主机已配置 `zhiqiao-open-mcp` 时优先走 MCP 工具；未配置 MCP 时自动回退到 `skills/zhiqiao-skills/scripts/zhiqiao_api.py`。
- 完整双模式操作指南与 6 子命令速查见 [skills/zhiqiao-skills/SKILL.md](skills/zhiqiao-skills/SKILL.md)。

## 2. 配置 MCP Server（Claude Desktop / Cherry Studio / Cursor）

如需在支持 MCP 的客户端中以原生工具形式挂载（包名与 CLI 保持 `zhiqiao-open-mcp` 向下兼容）：

```bash
cp .env.example .env          # 填入在智桥官网（https://www.zhiqiaoai.com）创建的 sk- 开头 API Key
cd mcp-server
python -m venv .venv
# Linux / macOS:
.venv/bin/python -m pip install -e ".[test]"
.venv/bin/zhiqiao-open-mcp
# Windows (PowerShell):
# .venv\Scripts\python -m pip install -e ".[test]"
# .venv\Scripts\zhiqiao-open-mcp
```

在 Claude Desktop / Cherry Studio / Cursor 中配置 stdio 命令：

```json
{
  "mcpServers": {
    "zhiqiao-skills": {
      "command": "zhiqiao-open-mcp",
      "env": {
        "ZHIQIAO_API_KEY": "${env:ZHIQIAO_API_KEY}"
      }
    }
  }
}
```

## 3. OpenAPI 契约与代码示例

- `skills/zhiqiao-skills/`：Agent Skill 指南（`SKILL.md`）与零依赖直调脚本（`scripts/zhiqiao_api.py`）。
- `mcp-server/`：基于 Python 官方 MCP SDK 的 stdio MCP Server（包名 `zhiqiao-open-mcp`）。
- `openapi/openapi.yaml`：智桥公网开放 API 契约（OpenAPI 2.0.0）与 13 项三段式 Scope 定义。
- `examples/`：curl、Python 与 TypeScript 调用示例。
- `scripts/scan_secrets.py`：公开前敏感信息与合规词扫描。

详细步骤见 [docs/quickstart.md](docs/quickstart.md)，完整公网契约见 [openapi/openapi.yaml](openapi/openapi.yaml)。

## 已上线 6 个公网能力

| 能力（MCP 工具 / CLI 子命令） | 公网接口（`https://api.zhiqiaocaijing.com`） | 所需 Scope | 计费 |
|------|------|------|------|
| `extract_data` / `extract-data` | `POST /zhiqiaoAgent/api/data/extract` | `data:factor:read` 或 `ai:report:run` | 是（扣算力，全失败/超时释放） |
| `get_extract_detail` / `get-extract-detail` | `GET /zhiqiaoAgent/api/task/{task_id}/extract_detail` | `data:factor:read` / `ai:report:run` / `ai:report:read` | 否（大表免费分页） |
| `list_data_catalog` / `list-catalog` | `GET /quant/data/catalog/` | `data:factor:read` | 否 |
| `list_strategies` / `list-strategies` | `POST /quant/listStrategiesBySession/` | `strategy:config:read` | 否 |
| `query_data` / `query-data` | `POST /quant/data/query/` | `data:factor:read` | 是（1 次算力/请求，全失败释放） |
| `generate_analysis_report` / `generate-report` | `POST /zhiqiaoAgent/api/task/create` + `GET /zhiqiaoAgent/api/task/{task_id}/status` | `ai:report:run` | 是（扣算力） |

## 13 项三段式 Scope 白名单

| Scope | 说明 | 是否扣算力 |
|------|------|------|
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

## 安全原则与漏洞联络

- API Key 只从环境变量 `ZHIQIAO_API_KEY`（兼容 `ZHIQIAO_OPEN_API_KEY`）读取，禁止通过命令行参数传递或写入对话、日志、错误信息与代码。
- 收费操作（`extract-data` / `query-data` / `generate-report`）默认拒绝执行，必须先展示完整参数与费用、获得用户明确确认后再传 `--confirm` 或 `require_confirm=true`，并自动附带唯一 `Idempotency-Key` 防重扣。
- 安全漏洞私密联络邮箱：`jakelin@zhiqiaoai.com`，详见 [SECURITY.md](SECURITY.md)。

## 本地验证

```bash
python -m pytest mcp-server/tests -q
python -m pytest skills/zhiqiao-skills/tests -q
python -m py_compile mcp-server/src/zhiqiao_open_mcp/*.py skills/zhiqiao-skills/scripts/zhiqiao_api.py
python -X utf8 scripts/scan_secrets.py
python -c "import yaml; yaml.safe_load(open('openapi/openapi.yaml', encoding='utf-8'))"
```

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
