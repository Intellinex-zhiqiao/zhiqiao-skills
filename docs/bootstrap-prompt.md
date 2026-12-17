# 发给任意 Agent 一口气装好并测通（全端开箱提示词）

把下方整段提示词直接复制发给任意 AI 客户端（**WorkBuddy / Codex / Claude Code / DSH / 千问办公 / Cursor / OpenClaw**），Agent 会自动读仓库指引、查 Key、按本端能力择优接通并完成 **0 算力自检**。

## 一键复制提示词

```text
请帮我接入「智桥财经（Zhiqiao Skills）」A 股行情、财务、因子与投研能力，按以下三步直接执行完，不要问废话：

1. 先阅读公开文档或仓库（国内免翻墙文档直读入口：https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/llms.txt ，同前缀亦支持 README.md、AGENTS.md、SKILL.md、openapi.yaml；公开代码仓库：https://github.com/Intellinex-zhiqiao/zhiqiao-skills 最新 main；优先读 AGENTS.md 或 llms.txt），按里面的公网基址 https://api.zhiqiaocaijing.com 与行动规范执行。

2. 自动检查当前环境是否已有智桥 API Key（检查环境变量 ZHIQIAO_API_KEY / ZHIQIAO_OPEN_API_KEY；若已有本地仓库也可运行 `python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py key-status` 检查本机加密库）：
   - 若未检测到 API Key：明确提醒我「前往智桥官网（https://www.zhiqiaoai.com）注册登录即可免费领取新手体验算力」，直接贴出 API Key 申领页 https://www.zhiqiaoai.com/developer/api-keys（如果你有打开浏览器的能力，主动询问或直接帮我打开该页面），指引我点击「新建 API Key」→「Skill / MCP 推荐」一键创建并复制；拿到后再继续下一步。严禁在聊天框粘贴明文 Key，严禁把明文 Key 写进代码、日志或配置文件。
   - 若已有 API Key：按当前环境的真实运行能力自动择优接入（不按客户端品牌硬分类）：
     * 只要当前环境具备本机终端 + Python（无论何种客户端）：首次本机安装/存 Key 前先向我确认，然后优先克隆/更新最新 `main` 并运行 `python3 setup_key.py`（无桌面用 `--cli`）走系统原生加密存 Key（严禁在聊天框贴明文 Key），再按支持程度接入原生 MCP（`zhiqiao-open-mcp`）或零依赖 Python CLI（`skills/zhiqiao-skills/scripts/zhiqiao_api.py`）。
     * 仅纯网页无终端环境（无本机 Python）：走零安装 HTTPS POST（通过客户端环境变量/安全变量传 `X-Api-Key`）。

3. 接通后立刻执行 0 算力自检（不扣算力）：
   - 调 `get_quota_balance`（或 `GET https://api.zhiqiaocaijing.com/vip/open/balance`）核对连通性与当前剩余算力；
   - 调 `list_data_catalog`（或 `GET https://api.zhiqiaocaijing.com/quant/data/catalog/?keyword=收盘价&limit=5`）搜「收盘价」验证因子目录可读。
   自检通过后，直接输出：① 已连通 + 当前接入方式；② 当前剩余算力；③ 可直接问你的 3 句真实示例。

4. 记住一条长期规则：0 算力自检与常规低消耗取数（1~3 算力）直接执行不打断；首次本机安装/存 Key 或预计高算力消耗（如深度智能体/大表批量取数）前先向我确认；不要因为目录没搜到某个词就猜做不到或擅自切源。
```

---

## 按真实运行能力自动择优路线

> **能力分流铁律**：只要当前环境具备本机终端 + Python，无论何种客户端（含 WorkBuddy / 千问办公 / DSH / Codex / Claude Code / OpenClaw / Cursor 等）均优先克隆/更新最新 `main` 并运行 `python3 setup_key.py`（无桌面 `--cli`）加密存 Key（严禁在聊天框贴明文 Key）+ CLI/MCP 接入；仅纯网页无终端环境才走 HTTPS POST。

| 运行环境能力 | 推荐接入档位 | 凭据保存方式 | 备注 |
| --- | --- | --- | --- |
| **本机终端 + Python + 支持 MCP** | 原生 MCP Server（`zhiqiao-open-mcp`） | `python3 setup_key.py`（系统原生加密，零明文配置） | 自带进度保活轮询、卡片展表与免费全量 CSV 导出 |
| **本机终端 + Python（不限客户端）** | 零依赖 Python CLI（`zhiqiao_api.py`） | `python3 setup_key.py`（无桌面 `--cli`） | 仅需 Python 3 标准库，无需 `pip install` |
| **仅纯网页无终端环境（无本机 Python）** | 零安装直连 HTTPS POST | 客户端环境变量 / 安全会话变量 | 10 秒直调 `extract` 与 `task/create` |

---

## 自检通过后，直接这样问

- `查一下昨日涨幅超过5%的股票`
- `查一下最近5分钟涨幅超过1%的股票`
- `查一下 PE 低于 20 且 ROE 大于 15% 的 A 股`
- `快速体检贵州茅台近期估值与财报`

**无 API Key 零门槛沙盒试跑（离线样例、0 算力）**：`python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py extract-data --query "昨日涨幅超过5%的股票" --demo`

> **安全边界**：API Key 以 `sk-` 开头，严禁硬编码到代码、提交记录、对话截图或日志中。本机加密库管理命令见 [README.md](../README.md) 与 [SECURITY.md](../SECURITY.md)。
