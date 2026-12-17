# 智桥开放平台能力路线图（Planned Roadmap）

本文档记录尚未正式纳入公网实时契约（[openapi/openapi.yaml](../openapi/openapi.yaml)）与 MCP/CLI 工具集的规划中能力。`openapi/openapi.yaml` 仅保留 **100% 线上实时可调用接口**。

## 规划中接口（暂未开放公网工具）

| 规划路径 | Method | 对应 Scope | 说明 | 当前替代方案 |
| --- | :---: | --- | --- | --- |
| `/quant/selection/create/` | `POST` | `strategy:selection:run` | 创建并持久化结构化文本选股任务 | **自然语言选股与盘中实时筛选请优先使用已上线的默认 #1 入口 `ask_zhiqiao_agent`（`POST /zhiqiaoAgent/api/task/create`）**；多日期/多指标批量拉表导出或补看明细请使用 `extract_data`（`POST /zhiqiaoAgent/api/data/extract`），大表可免费用 `get_extract_detail` 分页读取 |
| `/quant/selection/status/` | `GET` | `strategy:selection:run` | 查询结构化文本选股任务状态与分项结果 | 同上，优先使用 `ask_zhiqiao_agent` + `get_agent_task_status`（批量拉表走 `extract_data`） |
| `/quant/backtest/start/` | `POST` | `strategy:backtest:run` | 传入完整策略树发起新策略回测 | 查看已有回测历史与详情请使用已上线的 `list_backtest_history` / `get_backtest_detail` |

## 规划中 Scope 能力

以下三段式 Scope 已保留在开放平台权限白名单中，具体公网路径将在上线后补充至 `openapi/openapi.yaml`：

- `strategy:factor:read`：读取因子定义（规划中）
- `ml:model:read`：读取机器学习模型（规划中）
- `ml:task:run`：运行机器学习任务（规划中）
- `user:watchlist:read`：读取自选股（规划中）
- `user:watchlist:write`：修改自选股（规划中）
