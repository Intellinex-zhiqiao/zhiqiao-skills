"""智桥开放套件 MCP 工具入口（直连 https://api.zhiqiaocaijing.com）。"""

from __future__ import annotations

import urllib.parse
from typing import Any, Mapping

from mcp.server.fastmcp import FastMCP

from .client import (
    EXPORT_FORMAT_SPECS,
    GatewayError,
    ZhiqiaoOpenClient,
    atomic_write_bytes,
    build_billing_summary,
    expand_report_cards,
    validate_export_path,
    validate_report_id,
    verify_export_magic,
)

mcp = FastMCP(
    "zhiqiao-skills",
    instructions=(
        "Call Zhiqiao public APIs on https://api.zhiqiaocaijing.com using X-Api-Key. "
        "Before any billable or mutating call, you may call get_quota_balance for free to check "
        "available quota, show full parameters and cost (including extra web-search quota if "
        "enable_search=true on generate_analysis_report), ask the user for explicit confirmation, "
        "then pass require_confirm=true. Never reveal API keys."
    ),
)
_client: ZhiqiaoOpenClient | None = None

# 仅注册已完成公网直连契约对齐的 available 工具；
# method / path / operation_id 与 openapi/openapi.yaml 保持严格一致，由 test_contracts.py 强制校验。
TOOL_CONTRACTS = {
    "get_quota_balance": {
        "method": "get",
        "path": "/vip/open/balance",
        "operation_id": "getQuotaBalance",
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
    "generate_analysis_report": {
        "method": "post",
        "path": "/zhiqiaoAgent/api/task/create",
        "operation_id": "createAnalysisTask",
        "status_path": "/zhiqiaoAgent/api/task/{task_id}/status",
    },
    "export_report": {
        "method": "get",
        "path": "/zhiqiaoAgent/api/reports/{report_id}/pdf",
        "operation_id": "exportReportPdf",
    },
}


def gateway() -> ZhiqiaoOpenClient:
    global _client
    if _client is None:
        _client = ZhiqiaoOpenClient()
    return _client


def _suggest_catalog_keyword(bad_ids: list[str]) -> str:
    joined = " ".join(bad_ids).lower()
    if "close" in joined:
        return "收盘价"
    if "pe" in joined:
        return "市盈率"
    if "pb" in joined:
        return "市净率"
    return "收盘价"


def _summarize_query_data(data: Mapping[str, Any], billing: Mapping[str, int | None]) -> str:
    rows = data.get("rows") if isinstance(data.get("rows"), list) else []
    failed = data.get("failed") if isinstance(data.get("failed"), list) else []
    missing = data.get("missing") if isinstance(data.get("missing"), list) else []
    cost = billing.get("total_quota")
    bal = billing.get("balance_after")
    bal_part = f"，扣后余额 {bal}" if bal is not None else ""

    bad_ids = [str(f.get("id") or "").strip() for f in failed if isinstance(f, Mapping) and f.get("id")]
    if len(rows) == 0:
        if bad_ids:
            kw_hint = _suggest_catalog_keyword(bad_ids)
            bad_str = "、".join(bad_ids)
            if cost is None or cost == 0:
                return (
                    f"无可用数据：没有找到指标 {bad_str}，返回 0 行，本次扣 0 算力"
                    f"{bal_part}，可运行 list-catalog --keyword {kw_hint} 查询真实 ID。"
                )
            return (
                f"无可用数据：指标 {bad_str} 查询失败，返回 0 行，本次实扣 {cost} 算力"
                f"{bal_part}，可运行 list-catalog --keyword {kw_hint} 查询真实 ID。"
            )
        if cost is not None and cost > 0:
            return f"无可用数据（0 行，如非交易日或停牌），本次实扣 {cost} 算力{bal_part}。"
        return f"无可用数据（0 行，扣 0 算力{bal_part}）。"

    cost_part = f"，本次扣 {cost} 算力" if cost is not None else ""
    if failed or missing:
        parts: list[str] = []
        if bad_ids:
            parts.append(f"失败项：{'、'.join(bad_ids)}")
        miss_ids = [str(m.get("id") or m.get("name") or "").strip() for m in missing if isinstance(m, Mapping)]
        miss_ids = [m for m in miss_ids if m]
        if miss_ids:
            parts.append(f"缺失项：{'、'.join(miss_ids)}")
        detail_str = "；".join(parts)
        return f"部分完成：返回 {len(rows)} 行（{detail_str}）{cost_part}{bal_part}。"

    return f"完整完成：返回 {len(rows)} 行{cost_part}{bal_part}。"


def _summarize_extract_data(data: Mapping[str, Any], billing: Mapping[str, int | None]) -> str:
    groups = data.get("groups") if isinstance(data.get("groups"), list) else []
    meta = data.get("meta") if isinstance(data.get("meta"), Mapping) else {}
    partial_errors = meta.get("partial_errors") if isinstance(meta.get("partial_errors"), list) else []
    extract_id = str(data.get("extract_id") or data.get("task_id") or "").strip()
    total_rows = sum(
        len(g.get("results") or [])
        for g in groups
        if isinstance(g, Mapping) and isinstance(g.get("results"), list)
    )
    cost = billing.get("total_quota")
    bal = billing.get("balance_after")
    cost_part = f"，本次扣 {cost} 算力" if cost is not None else ""
    bal_part = f"，扣后余额 {bal}" if bal is not None else ""
    ref_part = f"（extract_id={extract_id}，可用 get_extract_detail 免费分页回读）" if extract_id else ""

    if total_rows == 0:
        if cost is not None and cost > 0:
            return f"无可用数据（0 行），本次实扣 {cost} 算力{bal_part}{ref_part}。"
        return f"无可用数据（0 行，扣 0 算力{bal_part}）{ref_part}。"

    if partial_errors or data.get("truncated"):
        notes: list[str] = []
        if partial_errors:
            err_titles = [
                str(e.get("title") or e.get("item_key") or "未知项")
                for e in partial_errors
                if isinstance(e, Mapping)
            ]
            notes.append(f"失败项：{'、'.join(err_titles)}")
        if data.get("truncated"):
            notes.append("存在大表截断，可分页拉取全量")
        return f"部分完成：返回 {len(groups)} 组共 {total_rows} 行（{'；'.join(notes)}）{cost_part}{bal_part}{ref_part}。"

    return f"完整完成：返回 {len(groups)} 组共 {total_rows} 行{cost_part}{bal_part}{ref_part}。"


def _summarize_report(
    data: Mapping[str, Any],
    billing: Mapping[str, int | None],
    *,
    export_info: Mapping[str, Any] | None = None,
) -> str:
    status = str(data.get("status") or "").strip().lower()
    task_id = str(data.get("task_id") or "").strip()
    report_id = str(data.get("report_id") or "").strip()
    prefix = "部分完成" if status == "partial" else "完整完成"
    refs = [p for p in (f"task_id={task_id}" if task_id else "", f"report_id={report_id}" if report_id else "") if p]
    ref_str = f"（{'，'.join(refs)}）" if refs else ""

    cost = billing.get("total_quota")
    s_quota = billing.get("search_quota")
    s_calls = billing.get("search_calls")
    bal = billing.get("balance_after")
    cost_bits: list[str] = []
    if cost is not None:
        cost_bits.append(f"本次扣 {cost} 算力")
    if s_quota:
        call_txt = f"/{s_calls} 次" if s_calls else ""
        cost_bits.append(f"含联网搜索 {s_quota} 算力{call_txt}")
    if bal is not None:
        cost_bits.append(f"扣后余额 {bal}")
    cost_str = f"，{'，'.join(cost_bits)}" if cost_bits else ""

    export_str = ""
    if export_info and export_info.get("output_path"):
        export_str = f"，已导出 {str(export_info.get('format') or '').upper()} 至 {export_info['output_path']}"
    return f"{prefix}：AI 投研分析报告已生成{ref_str}{cost_str}{export_str}。"


@mcp.tool()
async def get_quota_balance() -> dict[str, Any]:
    """查询当前 API Key 归属账号的可用算力余额与本月用量（免费只读，0 算力消耗）。"""
    contract = TOOL_CONTRACTS["get_quota_balance"]
    resp = await gateway().request("GET", contract["path"])
    data = gateway()._data(resp)
    remaining = data.get("remaining_quota") if data.get("remaining_quota") is not None else data.get("quota")
    monthly_used = data.get("monthly_used")
    monthly_limit = data.get("monthly_limit")
    plan_name = data.get("plan_name") or ""
    parts: list[str] = []
    if remaining is not None:
        parts.append(f"可用算力 {remaining}")
    if monthly_used is not None and monthly_limit is not None:
        parts.append(f"本月已用 {monthly_used}/{monthly_limit}")
    if plan_name:
        parts.append(f"套餐：{plan_name}")
    status_summary = "完整完成：" + ("；".join(parts) if parts else "已获取算力余额") + "（免费只读）。"
    return {"status_summary": status_summary, **data}


@mcp.tool()
async def list_data_catalog(
    keyword: str | None = None,
    category: str | None = None,
    stype: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """读取因子库目录或按关键词检索公开指标 id6（免费只读，需 data:factor:read）。

    不传过滤参数时返回一级数据大类与条数；传入 keyword / category / stype 时按条件检索公开指标 ID。
    """
    contract = TOOL_CONTRACTS["list_data_catalog"]
    params: dict[str, Any] = {}
    if keyword and keyword.strip():
        params["keyword"] = keyword.strip()
    if category and category.strip():
        params["category"] = category.strip()
    if stype and stype.strip():
        params["stype"] = stype.strip()
    if params or (limit is not None and limit != 20):
        params["limit"] = limit

    resp = await gateway().request("GET", contract["path"], params=params or None)
    data = gateway()._data(resp)

    items = data.get("items") if isinstance(data.get("items"), list) else []
    categories = data.get("categories") if isinstance(data.get("categories"), list) else []
    sample_id = ""
    if items and isinstance(items[0], Mapping):
        sample_id = str(items[0].get("id6") or items[0].get("id") or "").strip()

    code_format_hint = "A股代码如 600519.SH / 000858.SZ，指数如 000016.SH"
    query_example = (
        f"query_data(ids=['{sample_id}'], start='2025-01-02', end='2025-01-10', codes=['600519.SH'], require_confirm=True)"
        if sample_id
        else "list_data_catalog(keyword='收盘价', limit=10)"
    )

    if items:
        status_summary = (
            f"完整完成：匹配到 {len(items)} 个指标"
            + (f"（示例 id6={sample_id}，代码格式：{code_format_hint}）" if sample_id else "")
            + "。"
        )
    elif categories:
        total_cnt = sum(int(c.get("count") or 0) for c in categories if isinstance(c, Mapping))
        status_summary = (
            f"完整完成：共 {len(categories)} 个一级数据大类（累计 {total_cnt} 个指标）；"
            "可传 keyword/category/stype 检索公开 id6。"
        )
    else:
        status_summary = "无可用数据：未匹配到目录条目，请调整 keyword/category 后重试。"

    return {
        "status_summary": status_summary,
        **data,
        "code_format_hint": code_format_hint,
        "query_example": query_example,
    }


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
    """按指标 ID 批量查询因子库时序（收费，按查询规模阶梯扣算力，起步 2 算力，全失败自动退还，需 data:factor:read）。

    调用前可先免费调用 get_quota_balance 查看余额；单次区间（含首尾）最多 30 天、ids 最多 10 个、codes 最多 20 个；
    必须先展示参数与费用并获得用户明确确认后再传 require_confirm=true。
    """
    contract = TOOL_CONTRACTS["query_data"]
    payload: dict[str, Any] = {"ids": ids, "start": start, "end": end}
    if codes:
        payload["codes"] = codes
    data = await gateway().paid_request(
        contract["path"],
        payload,
        require_confirm=require_confirm,
        operation="query_data",
        idempotency_key=idempotency_key,
    )
    billing = build_billing_summary(data, default_search_zero=True)
    status_summary = _summarize_query_data(data, billing)
    return {"status_summary": status_summary, "billing_summary": billing, **data}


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

    调用前可先免费调用 get_quota_balance 查看余额；同步返回结构化分组数据；
    大表返回首屏预览与 extract_id / item_key，可配合 get_extract_detail 免费分页拉取。
    必须展示参数与费用，获得用户明确同意后再传 require_confirm=true。
    """
    contract = TOOL_CONTRACTS["extract_data"]
    payload: dict[str, Any] = {"query": query}
    if as_of_date is not None:
        payload["as_of_date"] = as_of_date
    if max_rows is not None:
        payload["max_rows"] = max_rows
    if page_size is not None:
        payload["page_size"] = page_size
    data = await gateway().paid_request(
        contract["path"],
        payload,
        require_confirm=require_confirm,
        operation="extract_data",
        idempotency_key=idempotency_key,
        timeout=70.0,
    )
    billing = build_billing_summary(data, default_search_zero=True)
    status_summary = _summarize_extract_data(data, billing)
    return {"status_summary": status_summary, "billing_summary": billing, **data}


@mcp.tool()
async def get_extract_detail(
    task_id: str = "",
    round: int = 1,
    task_index: int = 0,
    item_key: str = "",
    page: int = 1,
    page_size: int = 50,
    include_preset: bool = False,
    extract_id: str | None = None,
) -> dict[str, Any]:
    """免费分页读取 extract_data 产出的大表明细（需 data:factor:read / ai:report:run / ai:report:read）。"""
    resolved_id = (task_id or extract_id or "").strip()
    if not resolved_id:
        raise ValueError("task_id (or extract_id) is required")
    contract = TOOL_CONTRACTS["get_extract_detail"]
    safe_id = urllib.parse.quote(resolved_id, safe="")
    path = contract["path"].format(task_id=safe_id)
    params = {
        "round": round,
        "task_index": task_index,
        "item_key": item_key,
        "page": page,
        "page_size": page_size,
        "include_preset": include_preset,
    }
    return await gateway().request("GET", path, params=params)


async def _hydrate_report_content(client: ZhiqiaoOpenClient, job: dict[str, Any]) -> dict[str, Any]:
    """免费回读报告全文与 cards，将 [[CARD:n]] 锚点自动展开为标准 Markdown 表格。"""
    enriched = dict(job)
    task_id = str(enriched.get("task_id") or "").strip()
    report_id = str(enriched.get("report_id") or "").strip()

    if not report_id and task_id:
        try:
            rep_list_resp = await client.request("GET", "/zhiqiaoAgent/api/reports", params={"limit": 20})
            rep_list = rep_list_resp.get("data") if isinstance(rep_list_resp.get("data"), list) else []
            for item in rep_list:
                if isinstance(item, Mapping) and str(item.get("task_id") or "").strip() == task_id:
                    cand = str(item.get("report_id") or "").strip()
                    if cand:
                        report_id = cand
                        break
        except Exception:
            pass

    if report_id:
        enriched["report_id"] = report_id
        try:
            safe_rid = urllib.parse.quote(validate_report_id(report_id), safe="")
            detail_resp = await client.request("GET", f"/zhiqiaoAgent/api/reports/{safe_rid}")
            detail = client._data(detail_resp)
            raw_body = detail.get("final_result") or detail.get("markdown") or detail.get("content") or ""
            cards = detail.get("cards") if isinstance(detail.get("cards"), list) else []
            if raw_body:
                expanded, replaced_cnt = expand_report_cards(str(raw_body), cards)
                enriched["final_result"] = expanded
                enriched["expanded_cards_count"] = replaced_cnt
            if cards:
                enriched["cards"] = cards
            if isinstance(detail.get("quota_consumed"), Mapping) and not enriched.get("quota_consumed"):
                enriched["quota_consumed"] = dict(detail["quota_consumed"])
        except Exception:
            pass

    if "expanded_cards_count" not in enriched:
        raw_body = enriched.get("final_result") or enriched.get("markdown") or enriched.get("content") or ""
        cards = enriched.get("cards") if isinstance(enriched.get("cards"), list) else []
        if raw_body and "[[CARD:" in str(raw_body):
            expanded, replaced_cnt = expand_report_cards(str(raw_body), cards)
            enriched["final_result"] = expanded
            enriched["expanded_cards_count"] = replaced_cnt

    return enriched


async def _do_export_report(
    client: ZhiqiaoOpenClient,
    *,
    report_id: str,
    format: str,
    output_path: str,
    prefetched_markdown: str | None = None,
) -> dict[str, Any]:
    clean_rid = validate_report_id(report_id)
    norm_fmt, target_path = validate_export_path(output_path, format)
    safe_rid = urllib.parse.quote(clean_rid, safe="")
    spec = EXPORT_FORMAT_SPECS[norm_fmt]

    if norm_fmt == "markdown":
        if prefetched_markdown is not None:
            md_text = prefetched_markdown
        else:
            detail_resp = await client.request("GET", spec["path"].format(report_id=safe_rid))
            detail = client._data(detail_resp)
            raw_body = detail.get("final_result") or detail.get("markdown") or detail.get("content") or ""
            cards = detail.get("cards") if isinstance(detail.get("cards"), list) else []
            md_text, _ = expand_report_cards(str(raw_body), cards)
        data_bytes = md_text.encode("utf-8")
    else:
        data_bytes, _, _ = await client.request_bytes(
            "GET",
            spec["path"].format(report_id=safe_rid),
            accept=spec["accept"],
            timeout=120.0,
        )
        verify_export_magic(data_bytes, norm_fmt)

    written = atomic_write_bytes(target_path, data_bytes)
    status_summary = (
        f"完整完成：已导出报告 {clean_rid} 为 {norm_fmt.upper()} 至 {target_path}（{written} 字节，0 额外算力）。"
    )
    return {
        "status_summary": status_summary,
        "report_id": clean_rid,
        "format": norm_fmt,
        "output_path": str(target_path),
        "bytes_written": written,
    }


@mcp.tool()
async def export_report(
    report_id: str,
    format: str = "pdf",
    output_path: str = "",
) -> dict[str, Any]:
    """免费导出历史分析报告为 PDF / DOCX / Markdown 并安全落盘（0 额外算力，需 ai:report:read）。

    - format="pdf"：下载服务端渲染的 PDF（校验 %PDF- 文件头）
    - format="docx"：下载服务端渲染的 Word（校验 PK\\x03\\x04 文件头）
    - format="markdown"：拉取报告全文与 cards 并自动将 [[CARD:n]] 展开为 Markdown 表格后落盘
    """
    if not output_path or not output_path.strip():
        raise ValueError("output_path is required")
    return await _do_export_report(
        gateway(),
        report_id=report_id,
        format=format,
        output_path=output_path,
    )


@mcp.tool()
async def generate_analysis_report(
    query: str,
    speed_mode: str = "normal",
    enable_search: bool = True,
    require_confirm: bool = False,
    export_format: str | None = None,
    output_path: str | None = None,
) -> dict[str, Any]:
    """创建并轮询 AI 投研分析报告任务（收费，需 ai:report:run）。

    调用前可先免费调用 get_quota_balance 查看余额；开启联网搜索（enable_search=true）时将按实际搜索次数
    额外扣除联网搜索算力。必须展示完整参数与费用并获得用户明确确认后再传 require_confirm=true。
    可选传 export_format（pdf/docx/markdown）与 output_path，完成后一步免费自动落盘。
    """
    if export_format is not None or output_path is not None:
        if not export_format or not output_path:
            raise ValueError("export_format 和 output_path 必须同时提供。")
        validate_export_path(output_path, export_format)

    contract = TOOL_CONTRACTS["generate_analysis_report"]
    payload: dict[str, Any] = {
        "query": query,
        "speed_mode": speed_mode,
        "enable_search": enable_search,
    }
    search_notice = (
        "当前已开启联网搜索，将按实际搜索次数额外扣除联网搜索算力。"
        if enable_search
        else ""
    )
    client = gateway()
    job = await client.submit_job(
        contract["path"],
        payload,
        status_path=contract["status_path"],
        require_confirm=require_confirm,
        operation="generate_analysis_report",
        extra_confirm_notice=search_notice,
    )
    enriched = await _hydrate_report_content(client, job)
    billing = build_billing_summary(enriched)

    export_info: dict[str, Any] | None = None
    if export_format and output_path:
        rid = str(enriched.get("report_id") or "").strip()
        if not rid:
            raise GatewayError("报告已生成但未返回 report_id，无法自动导出文件。")
        cand_md = enriched.get("final_result") or enriched.get("markdown") or enriched.get("content") or ""
        prefetched_md = str(cand_md) if (export_format.strip().lower() == "markdown" and str(cand_md).strip()) else None
        export_info = await _do_export_report(
            client,
            report_id=rid,
            format=export_format,
            output_path=output_path,
            prefetched_markdown=prefetched_md,
        )
        enriched["export"] = export_info

    status_summary = _summarize_report(enriched, billing, export_info=export_info)
    return {"status_summary": status_summary, "billing_summary": billing, **enriched}


def main() -> None:
    """以 stdio transport 启动 MCP 服务。"""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
