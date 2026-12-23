from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

EXPECTED_17_TOOLS = {
    "get_quota_balance",
    "list_data_catalog",
    "list_strategies",
    "load_strategy",
    "list_backtest_history",
    "get_backtest_detail",
    "query_data",
    "extract_data",
    "get_extract_detail",
    "export_extract_csv",
    "ask_zhiqiao_agent",
    "get_agent_task_status",
    "list_reports",
    "export_report",
    "run_factor_icir",
    "get_factor_icir_progress",
    "stop_factor_icir",
}

READONLY_TOOLS = {
    "get_quota_balance",
    "list_data_catalog",
    "list_strategies",
    "load_strategy",
    "list_backtest_history",
    "get_backtest_detail",
    "get_extract_detail",
    "get_agent_task_status",
    "list_reports",
    "get_factor_icir_progress",
}
FREE_MUTATING_TOOLS = {"export_report", "export_extract_csv", "stop_factor_icir"}
PAID_ACTION_TOOLS = {
    "query_data",
    "extract_data",
    "ask_zhiqiao_agent",
    "run_factor_icir",
}


class _LocalMockApiServer:
    """Offline loopback HTTP server for end-to-end MCP stdio protocol testing."""

    def __init__(self) -> None:
        self.icir_polls = 0
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, status: int, payload: Any) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                outer.requests.append(("GET", self.path, None))
                if self.path == "/vip/open/balance":
                    self._send_json(
                        200,
                        {
                            "code": 0,
                            "data": {
                                "remaining_quota": 321,
                                "monthly_used": 79,
                                "monthly_limit": 400,
                                "plan_name": "测试版",
                                "vip_level": 1,
                                "api_key_quota_used": 0,
                                "api_key_quota_limit": 100,
                                "as_of": 1765353600,
                            },
                        },
                    )
                    return
                if self.path == "/zhiqiaoAgent/api/task/tsk_stdio_1/status":
                    self._send_json(
                        200,
                        {
                            "task_id": "tsk_stdio_1",
                            "status": "completed",
                            "report_id": "rpt_stdio_1",
                            "final_result": "# Stdio Report",
                            "planner_output": {"intent": "stock_diagnosis", "intent_chinese_name": "个股诊断"},
                        },
                    )
                    return
                if self.path.startswith("/zhiqiaoAgent/api/reports?"):
                    self._send_json(
                        200,
                        [
                            {
                                "report_id": "rpt_stdio_1",
                                "task_id": "tsk_stdio_1",
                                "conversation_id": "conv_1234567890abcdef",
                                "title": "茅台体检报告",
                                "created_at": "2026-12-10T10:00:00Z",
                                "intent_chinese_name": "个股诊断",
                                "abstract": "不应返回的摘要",
                                "preview": "不应返回的预览",
                                "deleted": False,
                            },
                            {
                                "report_id": "rpt_deleted",
                                "title": "已删除报告",
                                "deleted": True,
                            },
                        ],
                    )
                    return
                if self.path == "/zhiqiaoAgent/api/reports/rpt_stdio_1":
                    self._send_json(
                        200,
                        {
                            "report_id": "rpt_stdio_1",
                            "final_result": "# Stdio Report\n\n[[CARD:1]]",
                            "cards": [
                                {
                                    "id": 1,
                                    "type": "kv",
                                    "title": "摘要",
                                    "items": [{"k": "结论", "v": "OK"}],
                                }
                            ],
                        },
                    )
                    return
                self._send_json(404, {"detail": f"unknown path: {self.path}"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                body = json.loads(raw.decode("utf-8")) if raw else None
                outer.requests.append(("POST", self.path, body))
                if self.path == "/zhiqiaoAgent/api/data/extract":
                    self._send_json(
                        200,
                        {
                            "code": 0,
                            "message": "ok",
                            "data": {
                                "task_id": "ext_stdio_1",
                                "extract_id": "ext_stdio_1",
                                "as_of_date": "2026-12-10",
                                "truncated": False,
                                "groups": [
                                    {
                                        "group_idx": 0,
                                        "columns": ["code", "close"],
                                        "results": [{"code": "600519.SH", "close": 1500.0}],
                                    }
                                ],
                                "meta": {"quota_charged": 1},
                            },
                        },
                    )
                    return
                if self.path == "/quant/calIcr/":
                    self._send_json(
                        202,
                        {"msg": True, "data": {"status": "queued", "task_id": "icir_stdio_1"}},
                    )
                    return
                if self.path == "/quant/calIcr/progress/":
                    outer.icir_polls += 1
                    if outer.icir_polls == 1:
                        self._send_json(
                            200,
                            {"msg": True, "data": {"status": "running", "task_id": "icir_stdio_1", "n": 10}},
                        )
                    else:
                        self._send_json(
                            200,
                            {
                                "msg": True,
                                "data": {
                                    "status": "done",
                                    "task_id": "icir_stdio_1",
                                    "quota_charged": 5,
                                    "summary": {
                                        "ic_mean": 0.04,
                                        "ir": 0.65,
                                        "ic_positive_prob": 0.6,
                                        "layer_returns": {"L1": 0.01, "L5": 0.08},
                                        "long_short_direction": "L5-L1",
                                        "long_short_return": 0.07,
                                    },
                                    "ic": [0.01] * 200,
                                },
                            },
                        )
                    return
                self._send_json(404, {"detail": f"unknown path: {self.path}"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_LocalMockApiServer":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3)


def _extract_tool_json(call_result: Any) -> dict[str, Any]:
    if getattr(call_result, "structuredContent", None):
        return dict(call_result.structuredContent)
    for item in call_result.content:
        text = getattr(item, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"no JSON payload in CallToolResult: {call_result}")


@pytest.mark.asyncio
async def test_real_mcp_stdio_initialize_list_tools_and_call_with_progress() -> None:
    with _LocalMockApiServer() as mock_api:
        env = dict(os.environ)
        env["ZHIQIAO_API_KEY"] = "sk-test-" + "stdio_protocol_001"
        env["ZHIQIAO_BASE_URL"] = mock_api.base_url
        env["ZHIQIAO_DISABLE_UPDATE_CHECK"] = "1"
        env["PYTHONUTF8"] = "1"
        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "zhiqiao_open_mcp.server"],
            env=env,
        )

        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                init_res = await session.initialize()
                assert init_res.serverInfo.name == "zhiqiao-skills"

                listed = await session.list_tools()
                tools_by_name = {t.name: t for t in listed.tools}
                assert set(tools_by_name) == EXPECTED_17_TOOLS
                assert len(tools_by_name) == 17
                assert "generate_analysis_report" not in tools_by_name
                assert "get_report_status" not in tools_by_name

                for name, tool in tools_by_name.items():
                    props = (tool.inputSchema or {}).get("properties", {})
                    assert "ctx" not in props, f"{name} exposed ctx in inputSchema"
                    ann = tool.annotations
                    assert ann is not None, f"{name} missing annotations"
                    assert ann.destructiveHint is False, name
                    assert ann.openWorldHint is True, name
                    if name in READONLY_TOOLS:
                        assert ann.readOnlyHint is True, name
                        assert ann.idempotentHint is True, name
                    elif name in FREE_MUTATING_TOOLS:
                        assert ann.readOnlyHint is False, name
                        assert ann.idempotentHint is True, name
                    elif name in PAID_ACTION_TOOLS:
                        assert ann.readOnlyHint is False, name
                        assert ann.idempotentHint is False, name

                # 1. Free tool call over real stdio JSON-RPC
                bal_res = await session.call_tool("get_quota_balance", {})
                assert bal_res.isError is False
                bal_data = _extract_tool_json(bal_res)
                assert bal_data["remaining_quota"] == 321

                # 2. Paid tool with dry_run=True or legacy require_confirm=False returns non-charging preview without calling HTTP
                req_before = len(mock_api.requests)
                dry_res = await session.call_tool(
                    "extract_data", {"query": "贵州茅台收盘价", "dry_run": True}
                )
                assert dry_res.isError is False
                dry_data = _extract_tool_json(dry_res)
                assert dry_data["dry_run"] is True
                assert dry_data["charged"] is False
                assert len(mock_api.requests) == req_before

                legacy_preview = await session.call_tool(
                    "extract_data", {"query": "贵州茅台收盘价", "require_confirm": False}
                )
                assert legacy_preview.isError is False
                legacy_data = _extract_tool_json(legacy_preview)
                assert legacy_data["dry_run"] is True
                assert legacy_data["charged"] is False
                assert len(mock_api.requests) == req_before

                # 3. Paid tool executes directly by default (omitting require_confirm) and streams progress notifications
                progress_events: list[tuple[float, float | None, str | None]] = []

                async def on_progress(
                    progress: float, total: float | None, message: str | None
                ) -> None:
                    progress_events.append((progress, total, message))

                ext_res = await session.call_tool(
                    "extract_data",
                    {"query": "贵州茅台收盘价"},
                    progress_callback=on_progress,
                )
                assert ext_res.isError is False
                ext_data = _extract_tool_json(ext_res)
                assert ext_data["task_id"] == "ext_stdio_1"
                assert len(progress_events) >= 2
                assert progress_events[-1][0] >= progress_events[0][0]

                # 4. get_agent_task_status strips redundant cards and attaches execution_summary
                rpt_res = await session.call_tool(
                    "get_agent_task_status", {"task_id": "tsk_stdio_1"}
                )
                assert rpt_res.isError is False
                rpt_data = _extract_tool_json(rpt_res)
                assert rpt_data["status"] == "completed"
                assert "cards" not in rpt_data
                assert rpt_data["cards_inlined"] is True
                assert "| 结论 | OK |" in rpt_data["final_result"]
                assert rpt_data["execution_summary"]["analysis_type"] == "个股诊断"
                assert rpt_data["execution_summary"]["exportable_report_id"] == "rpt_stdio_1"

                # 5. list_reports filters deleted items and strips abstract/preview
                list_res = await session.call_tool("list_reports", {})
                assert list_res.isError is False
                list_data = _extract_tool_json(list_res)
                assert list_data["count"] == 1
                assert list_data["limit"] == 20
                assert list_data["reports"][0]["report_id"] == "rpt_stdio_1"
                assert "abstract" not in list_data["reports"][0]
                assert "preview" not in list_data["reports"][0]
                assert "attribution" in list_data
