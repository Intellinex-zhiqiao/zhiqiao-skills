"""智桥开放套件 MCP 工具入口（直连 https://api.zhiqiaocaijing.com）。"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from .client import ZhiqiaoOpenClient

mcp = FastMCP(
    "zhiqiao-skills",
    instructions=(
        "Call Zhiqiao public APIs on https://api.zhiqiaocaijing.com using X-Api-Key. "
        "Before any billable or mutating call, show full parameters and cost, ask the "
        "user for explicit confirmation, then pass require_confirm=true. Never reveal API keys."
    ),
)
_client: ZhiqiaoOpenClient | None = None

# 仅注册已完成公网直连契约对齐的 available 工具；
# method / path / operation_id 与 openapi/openapi.yaml 保持严格一致，由 test_contracts.py 强制校验。
TOOL_CONTRACTS = {
    "extract_data": {
        "method": "post",
        "path": "/zhiqiaoAgent/api/data/extract",
        "operation_id": "extractData",
    },
    "get_extract_detail": {
        "method": "get",
        "path": "/zhiqiaoAgent/api/task/{task_id}/extract_detail",
        "operation_id": "getExtractDetail",
    },
    "list_data_catalog": {
        "method": "get",
        "path": "/quant/data/catalog/",
        "operation_id": "listDataCatalog",
    },
    "list_strategies": {
        "method": "post",
        "path": "/quant/listStrategiesBySession/",
        "operation_id": "listStrategies",
    },
    "query_data": {
        "method": "post",
        "path": "/quant/data/query/",
        "operation_id": "queryData",
    },
    "generate_analysis_report": {
        "method": "post",
        "path": "/zhiqiaoAgent/api/task/create",
        "operation_id": "createAnalysisTask",
        "status_path": "/zhiqiaoAgent/api/task/{task_id}/status",
    },
}


def gateway() -> ZhiqiaoOpenClient:
    global _client
    if _client is None:
        _client = ZhiqiaoOpenClient()
    return _client


@mcp.tool()
async def extract_data(
    query: str,
    as_of_date: str | None = None,
    max_rows: int | None = None,
    page_size: int | None = None,
    idempotency_key: str | None = None,
    require_confirm: bool = False,
) -> dict[str, Any]:
    """自然语言一步提取结构化行情/财务/因子数据（收费，扣算力，需 data:factor:read 或 ai:report:run）。

    同步返回结构化分组数据；大表返回首屏预览与 task_id / item_key，可配合 get_extract_detail 免费分页拉取。
    调用前必须展示参数与费用，获得用户明确同意后再传 require_confirm=true。
    """
    contract = TOOL_CONTRACTS["extract_data"]
    payload: dict[str, Any] = {"query": query}
    if as_of_date is not None:
        payload["as_of_date"] = as_of_date
    if max_rows is not None:
        payload["max_rows"] = max_rows
    if page_size is not None:
        payload["page_size"] = page_size
    return await gateway().paid_request(
        contract["path"],
        payload,
        require_confirm=require_confirm,
        operation="extract_data",
        idempotency_key=idempotency_key,
        timeout=70.0,
    )


@mcp.tool()
async def get_extract_detail(
    task_id: str,
    round: int = 1,
    task_index: int = 0,
    item_key: str = "",
    page: int = 1,
    page_size: int = 50,
    include_preset: bool = False,
) -> dict[str, Any]:
    """免费分页读取 extract_data 产出的大表明细（需 data:factor:read / ai:report:run / ai:report:read）。"""
    contract = TOOL_CONTRACTS["get_extract_detail"]
    path = contract["path"].format(task_id=task_id)
    params = {
        "round": round,
        "task_index": task_index,
        "item_key": item_key,
        "page": page,
        "page_size": page_size,
        "include_preset": include_preset,
    }
    return await gateway().request("GET", path, params=params)


@mcp.tool()
async def list_data_catalog() -> dict[str, Any]:
    """读取因子库一级数据大类清单与条数（免费，需 data:factor:read）。"""
    contract = TOOL_CONTRACTS["list_data_catalog"]
    resp = await gateway().request("GET", contract["path"])
    return gateway()._data(resp)


@mcp.tool()
async def list_strategies() -> dict[str, Any]:
    """读取当前 API Key 归属用户的策略列表（免费，需 strategy:config:read）。"""
    contract = TOOL_CONTRACTS["list_strategies"]
    resp = await gateway().request("POST", contract["path"], json={})
    return gateway()._data(resp)


@mcp.tool()
async def query_data(
    ids: list[str],
    start: str,
    end: str,
    codes: list[str] | None = None,
    idempotency_key: str | None = None,
    require_confirm: bool = False,
) -> dict[str, Any]:
    """按指标 ID 批量查询因子库时序（收费，按查询规模阶梯扣算力（起步 2 算力，全失败自动退还），需 data:factor:read）。

    单次区间（含首尾）最多 30 天、ids 最多 10 个、codes 最多 20 个；
    必须先展示参数与费用并获得用户明确确认后再传 require_confirm=true。
    """
    contract = TOOL_CONTRACTS["query_data"]
    payload: dict[str, Any] = {"ids": ids, "start": start, "end": end}
    if codes:
        payload["codes"] = codes
    return await gateway().paid_request(
        contract["path"],
        payload,
        require_confirm=require_confirm,
        operation="query_data",
        idempotency_key=idempotency_key,
    )


@mcp.tool()
async def generate_analysis_report(
    query: str,
    speed_mode: str = "normal",
    enable_search: bool = True,
    require_confirm: bool = False,
) -> dict[str, Any]:
    """创建并轮询 AI 投研分析报告任务（收费，需 ai:report:run）。

    调用前必须先展示完整参数与费用并获得用户明确确认后再传 require_confirm=true。
    """
    contract = TOOL_CONTRACTS["generate_analysis_report"]
    payload: dict[str, Any] = {
        "query": query,
        "speed_mode": speed_mode,
        "enable_search": enable_search,
    }
    return await gateway().submit_job(
        contract["path"],
        payload,
        status_path=contract["status_path"],
        require_confirm=require_confirm,
        operation="generate_analysis_report",
    )


def main() -> None:
    """以 stdio transport 启动 MCP 服务。"""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
