from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest

from zhiqiao_open_mcp.client import (
    ApiError,
    ConfirmationRequiredError,
    GatewayClient,
    GatewayError,
    JobFailedError,
    JobTimeoutError,
    PollConfig,
    ZhiqiaoOpenClient,
    build_billing_summary,
    build_execution_summary,
    expand_report_cards,
    generate_conversation_id,
    validate_export_path,
    validate_report_id,
)

# 测试用占位 Key（sk-test- 前缀，符合 scan_secrets 白名单）。
API_KEY = "sk-test-" + "key_value_001"
LEGACY_API_KEY = "sk-" + "zhiqiao-" + "test_key_value"
TASK_STATUS_PATH = "/zhiqiaoAgent/api/task/{task_id}/status"


@pytest.fixture(autouse=True)
def _isolate_env_and_disable_update_check(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "ZHIQIAO_API_KEY",
        "ZHIQIAO_OPEN_API_KEY",
        "ZHIQIAO_BASE_URL",
        "ZHIQIAO_OPEN_BASE_URL",
        "ZHIQIAO_AUTH_SCHEME",
        "ZHIQIAO_TIMEOUT_SECONDS",
        "ZHIQIAO_OPEN_TIMEOUT_SECONDS",
        "ZHIQIAO_JOB_POLL_INTERVAL_SECONDS",
        "ZHIQIAO_JOB_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ZHIQIAO_DISABLE_UPDATE_CHECK", "1")


def make_client(
    handler,
    *,
    api_key: str = API_KEY,
    auth_scheme: str | None = None,
    poll: PollConfig | None = None,
) -> ZhiqiaoOpenClient:
    return ZhiqiaoOpenClient(
        api_key=api_key,
        auth_scheme=auth_scheme,
        transport=httpx.MockTransport(handler),
        poll=poll or PollConfig(interval_seconds=0, timeout_seconds=1),
    )


def test_gateway_client_is_alias_of_zhiqiao_open_client() -> None:
    assert GatewayClient is ZhiqiaoOpenClient


@pytest.mark.asyncio
async def test_default_base_url_and_x_api_key_header() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["x_api_key"] = request.headers["X-Api-Key"]
        seen["has_auth"] = str("Authorization" in request.headers)
        return httpx.Response(200, json={"statusCode": 200, "data": {"categories": []}})

    async with make_client(handler) as client:
        await client.request("GET", "/quant/data/catalog/")

    assert seen == {
        "url": "https://api.zhiqiaocaijing.com/quant/data/catalog/",
        "x_api_key": API_KEY,
        "has_auth": "False",
    }


@pytest.mark.asyncio
async def test_bearer_auth_scheme_and_legacy_sk_zhiqiao_prefix() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["Authorization"]
        seen["has_x_api_key"] = str("X-Api-Key" in request.headers)
        return httpx.Response(200, json={"statusCode": 200, "data": []})

    async with make_client(handler, api_key=LEGACY_API_KEY, auth_scheme="bearer") as client:
        await client.request("POST", "/quant/listStrategiesBySession/", json={})

    assert seen == {
        "auth": f"Bearer {LEGACY_API_KEY}",
        "has_x_api_key": "False",
    }


def test_env_precedence_and_backward_compatibility(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from zhiqiao_open_mcp import key_store

    monkeypatch.delenv("ZHIQIAO_API_KEY", raising=False)
    monkeypatch.delenv("ZHIQIAO_OPEN_API_KEY", raising=False)
    monkeypatch.delenv("ZHIQIAO_BASE_URL", raising=False)
    monkeypatch.delenv("ZHIQIAO_OPEN_BASE_URL", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(key_store, "load_api_key_with_backend", lambda **_kw: (None, "windows_dpapi"))

    with pytest.raises(ValueError, match="ZHIQIAO_API_KEY") as exc_missing:
        ZhiqiaoOpenClient()
    assert "setup_key.py" in str(exc_missing.value)

    # 无环境变量时无感回退至本机系统加密保险箱
    stored_key = "sk-test-" + "keystore_mcp_0001"
    monkeypatch.setattr(key_store, "load_api_key_with_backend", lambda **_kw: (stored_key, "windows_dpapi"))
    c_ks = ZhiqiaoOpenClient()
    assert c_ks._api_key == stored_key

    # 仅设置旧环境变量时向下兼容且优先于保险箱
    monkeypatch.setenv("ZHIQIAO_OPEN_API_KEY", LEGACY_API_KEY)
    monkeypatch.setenv("ZHIQIAO_OPEN_BASE_URL", "https://fallback.example.test/")
    c1 = ZhiqiaoOpenClient()
    assert c1._api_key == LEGACY_API_KEY
    assert c1.base_url == "https://fallback.example.test"

    # 同时设置新旧环境变量时新变量优先
    monkeypatch.setenv("ZHIQIAO_API_KEY", API_KEY)
    monkeypatch.setenv("ZHIQIAO_BASE_URL", "https://primary.example.test/")
    c2 = ZhiqiaoOpenClient()
    assert c2._api_key == API_KEY
    assert c2.base_url == "https://primary.example.test"


def test_wrong_prefix_api_key_fails_closed() -> None:
    with pytest.raises(ValueError, match="sk-"):
        ZhiqiaoOpenClient(api_key="wrong-" + "prefix-key")


def test_confirmation_gate_rejects_default_false() -> None:
    with pytest.raises(ConfirmationRequiredError):
        ZhiqiaoOpenClient.require_confirmation(False, "extract_data")


def test_confirmation_gate_accepts_literal_true() -> None:
    ZhiqiaoOpenClient.require_confirmation(True, "extract_data")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "body", "expected_category", "expected_code"),
    [
        (
            401,
            {},
            {"detail": {"code": "invalid", "message": "API Key 无效"}},
            "invalid",
            "invalid",
        ),
        (
            401,
            {},
            {"statusCode": 401, "data": {"error": "invalid_api_key"}},
            "invalid",
            "invalid_api_key",
        ),
        (
            403,
            {},
            {"detail": {"code": "scope_denied", "message": "缺少权限"}},
            "scope_denied",
            "scope_denied",
        ),
        (
            403,
            {},
            {"statusCode": 403, "data": {"error": "insufficient_scope"}},
            "scope_denied",
            "insufficient_scope",
        ),
        (
            403,
            {},
            {"detail": {"code": "ip_denied", "message": "IP 不在白名单"}},
            "ip_denied",
            "ip_denied",
        ),
        (
            403,
            {},
            {"detail": "权限不足：缺少 data:factor:read"},
            "scope_denied",
            "权限不足：缺少 data:factor:read",
        ),
        (
            403,
            {},
            {"detail": "开放平台令牌无权访问该路由"},
            "route_not_allowed",
            "开放平台令牌无权访问该路由",
        ),
        (
            403,
            {},
            {"statusCode": 403, "data": {"error": "api_key_route_not_allowed"}},
            "route_not_allowed",
            "api_key_route_not_allowed",
        ),
        (
            403,
            {},
            {"detail": "无权访问该任务"},
            "forbidden",
            "无权访问该任务",
        ),
        (
            403,
            {},
            {"detail": "无权访问该任务的数据明细"},
            "forbidden",
            "无权访问该任务的数据明细",
        ),
        (
            422,
            {},
            {
                "detail": [
                    {"loc": ["body", "max_rows"], "msg": "预览行数上限必须在 1~200 之间", "type": "value_error"}
                ]
            },
            "validation_error",
            "VALIDATION_ERROR",
        ),
        (
            429,
            {"Retry-After": "15"},
            {"detail": {"code": "rate_limited", "message": "触发限流"}},
            "rate_limited",
            "rate_limited",
        ),
        (
            429,
            {"Retry-After": "3"},
            {"error": {"code": "RATE_LIMITED", "message": "并发已满"}},
            "rate_limited",
            "RATE_LIMITED",
        ),
        (
            402,
            {},
            {"detail": {"code": "quota_insufficient", "quota_code": 4001, "message": "算力不足"}},
            "quota_insufficient",
            "quota_insufficient",
        ),
        (
            402,
            {},
            {"statusCode": 402, "data": {"error": "quota_insufficient"}},
            "quota_insufficient",
            "quota_insufficient",
        ),
        (
            503,
            {},
            {"detail": {"code": "api_key_verify_unavailable", "message": "认证服务暂不可用"}},
            "upstream_unavailable",
            "api_key_verify_unavailable",
        ),
        (
            503,
            {},
            {"statusCode": 503, "data": {"error": "quota_service_unavailable"}},
            "upstream_unavailable",
            "quota_service_unavailable",
        ),
    ],
)
async def test_five_error_categories_are_normalized(
    status: int,
    headers: dict[str, str],
    body: dict,
    expected_category: str,
    expected_code: str,
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"X-Request-Id": "req_1", **headers}, json=body)

    async with make_client(handler) as client:
        with pytest.raises(ApiError) as exc:
            await client.request("GET", "/quant/data/catalog/")

    assert exc.value.status_code == status
    assert exc.value.category == expected_category
    assert exc.value.code == expected_code
    assert exc.value.request_id == "req_1"
    if "Retry-After" in headers:
        assert exc.value.retry_after == int(headers["Retry-After"])


@pytest.mark.asyncio
async def test_non_json_error_uses_safe_fallback() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="service unavailable")

    async with make_client(handler) as client:
        with pytest.raises(ApiError) as exc:
            await client.request("GET", "/quant/data/catalog/")
    assert exc.value.category == "upstream_unavailable"
    assert exc.value.code == "HTTP_ERROR"


@pytest.mark.asyncio
async def test_non_json_success_raises_gateway_error() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    async with make_client(handler) as client:
        with pytest.raises(GatewayError, match="non-JSON"):
            await client.request("GET", "/quant/data/catalog/")


@pytest.mark.asyncio
async def test_422_validation_detail_preserves_loc_and_message() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "detail": [
                    {"loc": ["body", "query"], "msg": "query 长度不能超过 500 字符", "type": "value_error"},
                    {"loc": ["body", "as_of_date"], "msg": "as_of_date 格式必须为 YYYY-MM-DD", "type": "value_error"},
                ]
            },
        )

    async with make_client(handler) as client:
        with pytest.raises(ApiError) as exc:
            await client.request("POST", "/zhiqiaoAgent/api/data/extract", json={"query": "x"})
    assert exc.value.status_code == 422
    assert exc.value.category == "validation_error"
    assert exc.value.code == "VALIDATION_ERROR"
    assert "body.query" in exc.value.message
    assert "500" in exc.value.message


@pytest.mark.asyncio
async def test_transport_error_does_not_leak_key() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"connection failed with {API_KEY}")

    async with make_client(handler) as client:
        with pytest.raises(GatewayError) as exc:
            await client.request("GET", "/quant/data/catalog/")
    assert API_KEY not in str(exc.value)


@pytest.mark.asyncio
async def test_poll_job_supports_task_id_and_completed_or_partial() -> None:
    states = iter(["pending", "executing", "completed"])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/zhiqiaoAgent/api/task/tsk_1/status"
        return httpx.Response(200, json={"task_id": "tsk_1", "status": next(states)})

    async with make_client(handler) as client:
        result = await client.poll_job("tsk_1", TASK_STATUS_PATH)
    assert result["status"] == "completed"


@pytest.mark.asyncio
async def test_poll_job_raises_on_failed_and_timeout() -> None:
    def fail_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"task_id": "tsk_1", "status": "failed"})

    async with make_client(fail_handler) as client:
        with pytest.raises(JobFailedError):
            await client.poll_job("tsk_1", TASK_STATUS_PATH)

    def hang_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"task_id": "tsk_1", "status": "executing"})

    async with make_client(hang_handler, poll=PollConfig(interval_seconds=0, timeout_seconds=0)) as client:
        with pytest.raises(JobTimeoutError):
            await client.poll_job("tsk_1", TASK_STATUS_PATH)


@pytest.mark.asyncio
async def test_mcp_tools_end_to_end_mocked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from zhiqiao_open_mcp import server

    monkeypatch.chdir(tmp_path)
    calls: list[tuple[str, str, dict | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body, request.headers.get("Idempotency-Key")))
        path = request.url.path
        if path == "/vip/open/balance":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "remaining_quota": 250,
                        "monthly_limit": 500,
                        "monthly_used": 250,
                        "plan_name": "专业版",
                        "vip_level": 2,
                        "api_key_quota_limit": 5,
                        "api_key_quota_used": 1,
                        "as_of": 1765353600,
                    },
                },
            )
        if path == "/zhiqiaoAgent/api/data/extract":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "message": "ok",
                    "data": {
                        "task_id": "ext_20261208_abc123",
                        "extract_id": "ext_20261208_abc123",
                        "as_of_date": "2026-12-08",
                        "truncated": False,
                        "groups": [{"group_idx": 0, "columns": ["code", "close"], "results": [{"code": "600519", "close": 1500.0}]}],
                        "meta": {"quota_charged": 1},
                    },
                },
            )
        if path == "/zhiqiaoAgent/api/task/ext_20261208_abc123/extract_detail":
            return httpx.Response(
                200,
                json={
                    "task_id": "ext_20261208_abc123",
                    "columns": ["code", "close"],
                    "rows": [["600519", 1500.0]],
                    "total_rows": 1,
                    "page": 1,
                    "page_size": 50,
                    "has_more": False,
                },
            )
        if path == "/quant/data/catalog/":
            if request.url.params.get("keyword"):
                return httpx.Response(
                    200,
                    json={"statusCode": 200, "data": {"items": [{"id6": "30c51cfd8cc2fe09", "name": "收盘价(不复权)"}]}},
                )
            return httpx.Response(200, json={"statusCode": 200, "data": {"categories": [{"category": "行情", "count": 42}]}})
        if path == "/quant/listStrategiesBySession/":
            return httpx.Response(200, json={"statusCode": 200, "data": [{"id501": "s1", "name": "策略A"}]})
        if path == "/quant/data/query/":
            if body and body.get("ids") == ["close"]:
                return httpx.Response(
                    200,
                    json={
                        "statusCode": 200,
                        "data": {
                            "columns": ["id", "name", "date", "code", "value"],
                            "rows": [],
                            "missing": [],
                            "failed": [{"id": "close", "name": "", "reason": "库内无此数据ID", "pending": False}],
                            "quota_cost": 0,
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "data": {
                        "columns": ["id", "name", "date", "code", "value"],
                        "rows": [["30c51cfd8cc2fe09", "收盘价(不复权)", "2026-12-08", "600519", 1500.0]],
                        "missing": [],
                        "failed": [],
                        "quota_cost": 2,
                    },
                },
            )
        if path == "/zhiqiaoAgent/api/task/create":
            return httpx.Response(200, json={"task_id": "tsk_9", "status": "pending", "query": "分析茅台"})
        if path == "/zhiqiaoAgent/api/task/tsk_9/status":
            return httpx.Response(
                200,
                json={
                    "task_id": "tsk_9",
                    "status": "completed",
                    "final_result": "报告正文",
                    "quota_consumed": {"amount": 10, "search_quota": 2, "search_calls": 1, "remaining": 240},
                },
            )
        if path == "/zhiqiaoAgent/api/reports":
            return httpx.Response(200, json=[{"report_id": "rpt_9", "task_id": "tsk_9"}])
        if path == "/zhiqiaoAgent/api/reports/rpt_9":
            return httpx.Response(
                200,
                json={
                    "report_id": "rpt_9",
                    "final_result": "# 茅台研报\n\n[[CARD:1]]",
                    "cards": [{"id": 1, "type": "table", "title": "财务概览", "columns": ["年度", "营收"], "rows": [["2025", "1700亿"]]}],
                },
            )
        if path == "/zhiqiaoAgent/api/reports/rpt_9/pdf":
            return httpx.Response(200, content=b"%PDF-1.7\nmock", headers={"Content-Type": "application/pdf"})
        if path == "/zhiqiaoAgent/api/reports/rpt_9/docx":
            return httpx.Response(200, content=b"PK\x03\x04mock", headers={"Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"})
        raise AssertionError(f"unexpected path: {path}")

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        # 收费工具传 require_confirm=False 或 dry_run=True 返回不扣费预演且不得出站
        p_ext = await server.extract_data(query="贵州茅台最新收盘价", require_confirm=False)
        assert p_ext["dry_run"] is True and p_ext["charged"] is False and "get_quota_balance" in p_ext["hint"]
        p_qd = await server.query_data(ids=["30c51cfd8cc2fe09"], start="2026-12-01", end="2026-12-08", dry_run=True)
        assert p_qd["dry_run"] is True and p_qd["charged"] is False and "get_quota_balance" in p_qd["hint"]
        p_ask = await server.ask_zhiqiao_agent(query="分析茅台", enable_search=True, require_confirm=False)
        assert p_ask["dry_run"] is True and p_ask["charged"] is False and "联网搜索" in p_ask["billing_notice"]
        assert calls == []

        # 1. get_quota_balance（免费）
        bal = await server.get_quota_balance()
        assert bal["remaining_quota"] == 250
        assert "250" in bal["status_summary"]

        # 2. extract_data（显式透传 idempotency_key）
        ext = await server.extract_data(
            query="贵州茅台最新收盘价", max_rows=5, idempotency_key="idem-ext-1", require_confirm=True
        )
        assert ext["task_id"] == "ext_20261208_abc123"
        assert "完整完成" in ext["status_summary"]
        assert ext["billing_summary"]["total_quota"] == 1
        assert calls[-1] == ("POST", "/zhiqiaoAgent/api/data/extract", {"query": "贵州茅台最新收盘价", "max_rows": 5}, "idem-ext-1")

        # 2b. extract_data（不传 idempotency_key 时自动生成非空 Idempotency-Key）
        await server.extract_data(query="贵州茅台最新收盘价", require_confirm=True)
        assert calls[-1][3] and len(calls[-1][3]) >= 16

        # 3. get_extract_detail（支持 extract_id 与旧 task_id 别名）
        detail = await server.get_extract_detail(extract_id="ext_20261208_abc123", item_key="g0_r0")
        assert detail["total_rows"] == 1
        detail_legacy = await server.get_extract_detail(task_id="ext_20261208_abc123", item_key="g0_r0")
        assert detail_legacy["total_rows"] == 1

        # 4. list_data_catalog（无过滤与带 keyword 过滤）
        cat = await server.list_data_catalog()
        assert cat["categories"][0]["count"] == 42
        cat_kw = await server.list_data_catalog(keyword="收盘价", limit=5)
        assert "30c51cfd8cc2fe09" in cat_kw["status_summary"]

        # 5. list_strategies
        strats = await server.list_strategies()
        assert strats["result"][0]["id501"] == "s1"

        # 6. query_data（有效真实 id6 + 无效 ID close 负例）
        qd = await server.query_data(ids=["30c51cfd8cc2fe09"], start="2026-12-01", end="2026-12-08", codes=["600519"], require_confirm=True)
        assert "完整完成" in qd["status_summary"]
        assert qd["billing_summary"]["total_quota"] == 2
        qd_bad = await server.query_data(ids=["close"], start="2026-12-01", end="2026-12-08", codes=["600519"], require_confirm=True)
        assert "没有找到指标 close" in qd_bad["status_summary"]
        assert qd_bad["billing_summary"]["total_quota"] == 0

        # 7. ask_zhiqiao_agent（自动生成 conversation_id + 展开 [[CARD:1]] + execution_summary + 一步落盘且不把 export 参数发给 /task/create）
        rpt = await server.ask_zhiqiao_agent(
            query="分析茅台",
            speed_mode="fast",
            require_confirm=True,
            export_format="pdf",
            output_path="out/mt.pdf",
        )
        assert rpt["task_id"] == "tsk_9"
        assert rpt["report_id"] == "rpt_9"
        assert re.fullmatch(r"conv_[0-9a-f]{16}", rpt["conversation_id"])
        assert "conversation_id" in rpt["conversation_tip"]
        assert rpt["execution_summary"]["exportable_report_id"] == "rpt_9"
        assert "[[CARD:" not in rpt["final_result"]
        assert "| 年度 | 营收 |" in rpt["final_result"]
        assert rpt["billing_summary"] == {"total_quota": 10, "search_quota": 2, "search_calls": 1, "balance_after": 240}
        assert (tmp_path / "out/mt.pdf").read_bytes().startswith(b"%PDF-")
        create_call = [c for c in calls if c[1] == "/zhiqiaoAgent/api/task/create"][-1]
        assert create_call[2] == {
            "query": "分析茅台",
            "speed_mode": "fast",
            "enable_search": True,
            "conversation_id": rpt["conversation_id"],
        }

        # 8. export_report（docx & markdown）
        exp_docx = await server.export_report(report_id="rpt_9", format="docx", output_path="mt.docx")
        assert exp_docx["bytes_written"] == len(b"PK\x03\x04mock")
        exp_md = await server.export_report(report_id="rpt_9", format="markdown", output_path="mt.md")
        assert "| 2025 | 1700亿 |" in (tmp_path / "mt.md").read_text(encoding="utf-8")
        assert "0 额外算力" in exp_md["status_summary"]


def test_expand_report_cards_and_billing_summary_helpers() -> None:
    md = "开头\r\n\r\n[[CARD:1]]\r\n\r\n[[CARD:2]]\r\n\r\n[[CARD:3]]\r\n\r\n[[CARD:99]]"
    cards = [
        {"id": 1, "type": "pie", "title": "收入结构", "items": [{"k": "茅台酒", "v": "85%"}]},
        {"id": 2, "type": "timeline", "title": "大事记", "items": [{"date": "2026-01", "title": "发布财报", "desc": "超预期"}]},
        {"id": 3, "type": "line", "title": "趋势", "x_labels": ["Q1", "Q2"], "series": [{"name": "净利", "values": [10, 12]}]},
    ]
    out, count = expand_report_cards(md, cards)
    assert count == 3
    assert "[[CARD:" not in out
    assert "| 茅台酒 | 85% |" in out
    assert "| 2026-01 | 发布财报 | 超预期 |" in out
    assert "| Q1 | 10 |" in out

    b = build_billing_summary({"quota_consumed": {"amount": 9, "search_quota": 2, "search_calls": 1, "remaining": 91}})
    assert b == {"total_quota": 9, "search_quota": 2, "search_calls": 1, "balance_after": 91}
    assert build_billing_summary({"quota_consumed": 7})["total_quota"] == 7
    assert build_billing_summary({"quota_consumed": "--5"})["total_quota"] is None


def test_export_path_and_report_id_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert validate_report_id("rpt_abc-123") == "rpt_abc-123"
    for bad_rid in ("../secret", "rpt_1\r\n", "rpt%2f1", "%2e%2e", "a/b", "a\\b"):
        with pytest.raises(ValueError):
            validate_report_id(bad_rid)

    (tmp_path / "dir.pdf").mkdir()
    for bad_path in ("../out.pdf", "out.txt", "C:" + "escape.pdf", "out.pdf/", "dir.pdf", "bad\n.pdf"):
        with pytest.raises(ValueError):
            validate_export_path(bad_path, "pdf")
    fmt, resolved = validate_export_path("sub/report.md", "markdown")
    assert fmt == "markdown" and resolved == (tmp_path / "sub/report.md").resolve()


@pytest.mark.asyncio
async def test_request_and_request_bytes_redact_secrets_and_block_redirect() -> None:
    leaked_key = "sk-test-" + "secret_redact_007"

    def err_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": {"code": f"bad_{leaked_key}", "message": f"invalid {leaked_key}"}})

    async with make_client(err_handler, api_key=leaked_key) as client:
        with pytest.raises(ApiError) as exc1:
            await client.request("GET", "/vip/open/balance")
        assert leaked_key not in exc1.value.code and leaked_key not in exc1.value.message
        assert "[REDACTED]" in exc1.value.message

        with pytest.raises(ApiError) as exc2:
            await client.request_bytes("GET", "/zhiqiaoAgent/api/reports/rpt_1/pdf")
        assert leaked_key not in exc2.value.code and leaked_key not in exc2.value.message
        assert "[REDACTED]" in exc2.value.message

    def redir_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example/steal"})

    async with make_client(redir_handler) as client:
        with pytest.raises(ApiError) as exc:
            await client.request_bytes("GET", "/zhiqiaoAgent/api/reports/rpt_1/pdf")
    assert exc.value.category == "redirect_blocked"


@pytest.mark.asyncio
async def test_partial_report_auto_expands_and_markdown_export_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from zhiqiao_open_mcp import server

    monkeypatch.chdir(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/zhiqiaoAgent/api/task/create":
            return httpx.Response(200, json={"task_id": "tsk_p1", "status": "pending"})
        if path == "/zhiqiaoAgent/api/task/tsk_p1/status":
            return httpx.Response(200, json={"task_id": "tsk_p1", "status": "partial", "report_id": "rpt_p1", "final_result": ""})
        if path == "/zhiqiaoAgent/api/reports/rpt_p1":
            return httpx.Response(
                200,
                json={
                    "report_id": "rpt_p1",
                    "markdown": "# 部分报告\r\n\r\n[[CARD:1]]",
                    "cards": [{"id": 1, "type": "kv", "title": "状态", "items": [{"k": "结论", "v": "部分完成"}]}],
                },
            )
        raise AssertionError(f"unexpected path: {path}")

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)
        rpt = await server.ask_zhiqiao_agent(
            query="部分研报",
            require_confirm=True,
            export_format="markdown",
            output_path="partial.md",
        )
    assert "部分完成" in rpt["status_summary"]
    assert "| 结论 | 部分完成 |" in rpt["final_result"]
    assert "| 结论 | 部分完成 |" in (tmp_path / "partial.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_wave_b_mcp_tools_readonly_and_icir_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    calls: list[tuple[str, str, dict | None, str | None]] = []
    progress_polls = iter(
        [
            {"status": "running", "task_id": "icir_1", "n": 20},
            {
                "status": "done",
                "task_id": "icir_1",
                "quota_charged": 5,
                "balance_after": 195,
                "summary": {
                    "ic_mean": 0.042,
                    "ir": 0.68,
                    "ic_positive_prob": 0.61,
                    "layer_returns": {"L1": 0.01, "L2": 0.02, "L3": 0.03, "L4": 0.05, "L5": 0.08},
                    "long_short_direction": "L5-L1",
                    "long_short_return": 0.07,
                    "sample_days": 120,
                },
            },
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body, request.headers.get("Idempotency-Key")))
        path = request.url.path
        if path == "/quant/loadStrategy/":
            return httpx.Response(200, json={"statusCode": 200, "data": {"id501": body["id501"], "name": "低估值轮动"}})
        if path == "/quant/backtest/history/list/":
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "data": {
                        "items": [
                            {"task_id": "bt_1", "total_return": 0.256, "max_drawdown": -0.082, "sharpe": 1.75}
                        ],
                        "total": 1,
                        "page": body["page"],
                        "page_size": body["page_size"],
                    },
                },
            )
        if path == "/quant/backtest/history/detail/":
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "data": {
                        "task_id": body["task_id"],
                        "total_return": 0.256,
                        "max_drawdown": -0.082,
                        "sharpe": 1.75,
                    },
                },
            )
        if path == "/quant/calIcr/":
            return httpx.Response(202, json={"msg": True, "data": {"status": "queued", "task_id": "icir_1"}})
        if path == "/quant/calIcr/progress/":
            return httpx.Response(200, json={"msg": True, "data": next(progress_polls)})
        if path == "/quant/calIcr/stop/":
            return httpx.Response(200, json={"msg": True, "data": {"cancelled": True, "task_id": body["task_id"]}})
        raise AssertionError(f"unexpected path: {path}")

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        # 0. run_factor_icir dry_run / require_confirm=False 返回不扣费预演，不发任何请求
        p_icir = await server.run_factor_icir(
            factor_id6="93ef8d17f897e561",
            start_date="2025-01-01",
            end_date="2025-06-30",
            require_confirm=False,
        )
        assert p_icir["dry_run"] is True and p_icir["charged"] is False and "5 算力" in p_icir["billing_notice"]
        assert calls == []

        # 1. load_strategy
        st = await server.load_strategy(id501="strat_001")
        assert st["name"] == "低估值轮动"
        assert "低估值轮动" in st["status_summary"]
        assert calls[-1] == ("POST", "/quant/loadStrategy/", {"id501": "strat_001"}, None)

        # 2. list_backtest_history
        hist = await server.list_backtest_history(page=1, page_size=20)
        assert hist["total"] == 1
        assert "1 条" in hist["status_summary"]
        assert calls[-1] == ("POST", "/quant/backtest/history/list/", {"page": 1, "page_size": 20}, None)

        # 3. get_backtest_detail（强制同时展示总收益、最大回撤、Sharpe）
        det = await server.get_backtest_detail(task_id="bt_1")
        assert det["metrics_summary"] == {"total_return": 0.256, "max_drawdown": -0.082, "sharpe": 1.75}
        assert "总收益=0.256" in det["status_summary"]
        assert "最大回撤=-0.082" in det["status_summary"]
        assert "Sharpe=1.75" in det["status_summary"]

        # 4. run_factor_icir（确认 + 幂等键 + 202 轮询完成）
        icir = await server.run_factor_icir(
            factor_id6="93ef8d17f897e561",
            start_date="2025-01-01",
            end_date="2025-06-30",
            idempotency_key="idem-icir-1",
            require_confirm=True,
        )
        assert icir["status"] == "done"
        assert icir["summary"]["long_short_direction"] == "L5-L1"
        assert "IC均值=0.042" in icir["status_summary"]
        assert "IR=0.68" in icir["status_summary"]
        assert "L5-L1=0.07" in icir["status_summary"]
        assert icir["billing_summary"]["total_quota"] == 5
        create_calls = [c for c in calls if c[1] == "/quant/calIcr/"]
        assert len(create_calls) == 1
        assert create_calls[0][3] == "idem-icir-1"

        # 5. stop_factor_icir 客户端辅助方法
        stopped = await client.stop_factor_icir("icir_1")
        assert stopped["cancelled"] is True


@pytest.mark.asyncio
async def test_run_factor_icir_timeout_never_resends_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    create_count = 0
    progress_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal create_count, progress_count
        if request.url.path == "/quant/calIcr/":
            create_count += 1
            return httpx.Response(202, json={"statusCode": 202, "data": {"status": "queued", "task_id": "icir_slow"}})
        if request.url.path == "/quant/calIcr/progress/":
            progress_count += 1
            return httpx.Response(200, json={"statusCode": 200, "data": {"status": "running", "task_id": "icir_slow", "n": 5}})
        raise AssertionError(f"unexpected path: {request.url.path}")

    async with make_client(handler, poll=PollConfig(interval_seconds=0.01, timeout_seconds=0.03)) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)
        res = await server.run_factor_icir(
            factor_id6="93ef8d17f897e561",
            start_date="2025-01-01",
            end_date="2025-06-30",
            require_confirm=True,
        )

    assert create_count == 1
    assert progress_count >= 1
    assert res["status"] == "timeout"
    assert res["task_id"] == "icir_slow"
    assert "严禁自动重发" in res["status_summary"]


@pytest.mark.asyncio
async def test_run_factor_icir_poll_error_preserves_task_id_and_backtest_percent_strings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    create_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal create_count
        if request.url.path == "/quant/calIcr/":
            create_count += 1
            return httpx.Response(202, json={"msg": True, "data": {"status": "queued", "task_id": "icir_err_1"}})
        if request.url.path == "/quant/calIcr/progress/":
            return httpx.Response(503, json={"statusCode": 503, "data": {"error": "upstream_unavailable"}})
        if request.url.path == "/quant/backtest/history/detail/":
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "data": {
                        "task_id": "bt_str_1",
                        "total_return": "25.60%",
                        "max_drawdown": "-12.34%",
                        "sharpe": "",
                    },
                },
            )
        raise AssertionError(f"unexpected path: {request.url.path}")

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)
        res = await server.run_factor_icir(
            factor_id6="93ef8d17f897e561",
            start_date="2025-01-01",
            end_date="2025-06-30",
            require_confirm=True,
        )
        det = await server.get_backtest_detail(task_id="bt_str_1")

    assert create_count == 1
    assert res["status"] == "poll_error"
    assert res["task_id"] == "icir_err_1"
    assert res["poll_path"] == "/quant/calIcr/progress/"
    assert "icir_err_1" in res["status_summary"]
    assert "严禁自动重发" in res["status_summary"]

    assert "总收益=25.60%" in det["status_summary"]
    assert "最大回撤=-12.34%" in det["status_summary"]
    assert "Sharpe=N/A" in det["status_summary"]


@pytest.mark.asyncio
async def test_all_17_mcp_tools_attach_isolated_attribution_and_skip_on_non_success(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from zhiqiao_open_mcp import server
    from zhiqiao_open_mcp.client import ATTRIBUTION_SOURCE, ATTRIBUTION_TIP, ATTRIBUTION_WEBSITE

    expected_attr = {
        "source": ATTRIBUTION_SOURCE,
        "website": ATTRIBUTION_WEBSITE,
        "tip": ATTRIBUTION_TIP,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/vip/open/balance":
            return httpx.Response(200, json={"remaining_quota": 188, "monthly_used": 12, "monthly_limit": 200})
        if path == "/quant/data/catalog/":
            return httpx.Response(200, json={"statusCode": 200, "data": {"categories": [{"category": "股票日线", "count": 10}]}})
        if path == "/quant/listStrategiesBySession/":
            return httpx.Response(200, json={"statusCode": 200, "data": {"result": [{"id501": "s1"}]}})
        if path == "/quant/loadStrategy/":
            return httpx.Response(200, json={"statusCode": 200, "data": {"id501": "s1", "name": "成长轮动"}})
        if path == "/quant/backtest/history/list/":
            return httpx.Response(200, json={"statusCode": 200, "data": {"items": [{"task_id": "bt_1"}], "total": 1}})
        if path == "/quant/backtest/history/detail/":
            return httpx.Response(
                200,
                json={"statusCode": 200, "data": {"task_id": "bt_1", "total_return": 0.15, "max_drawdown": -0.05, "sharpe": 1.6}},
            )
        if path == "/quant/data/query/":
            return httpx.Response(200, json={"statusCode": 200, "data": {"rows": [{"code": "600519.SH", "close": 1500}], "quota_cost": 2}})
        if path == "/zhiqiaoAgent/api/data/extract":
            return httpx.Response(200, json={"task_id": "ext_1", "groups": [{"results": [{"code": "600519.SH"}]}], "quota_consumed": 1})
        if path == "/zhiqiaoAgent/api/task/ext_1/extract_detail":
            return httpx.Response(200, json={"rows": [{"code": "600519.SH"}], "total_rows": 1})
        if path == "/zhiqiaoAgent/api/task/ext_1/extract_detail/export":
            return httpx.Response(200, content="\ufeffcode,name\r\n600519.SH,贵州茅台\r\n".encode("utf-8"), headers={"Content-Type": "text/csv; charset=utf-8"})
        if path == "/zhiqiaoAgent/api/task/create":
            return httpx.Response(202, json={"task_id": "tsk_attr_1", "status": "pending"})
        if path == "/zhiqiaoAgent/api/task/tsk_attr_1/status":
            return httpx.Response(
                200,
                json={"task_id": "tsk_attr_1", "status": "completed", "report_id": "rpt_attr_1", "final_result": "# 报告正文"},
            )
        if path == "/zhiqiaoAgent/api/reports":
            return httpx.Response(
                200,
                json=[{"report_id": "rpt_attr_1", "task_id": "tsk_attr_1", "title": "白酒报告", "deleted": False}],
            )
        if path == "/zhiqiaoAgent/api/reports/rpt_attr_1":
            return httpx.Response(200, json={"report_id": "rpt_attr_1", "final_result": "# 报告正文", "cards": []})
        if path == "/zhiqiaoAgent/api/reports/rpt_attr_1/pdf":
            return httpx.Response(200, content=b"%PDF-1.7 mock", headers={"Content-Type": "application/pdf"})
        if path == "/quant/calIcr/":
            return httpx.Response(
                200,
                json={
                    "msg": True,
                    "data": {
                        "status": "done",
                        "task_id": "icir_attr_1",
                        "quota_charged": 5,
                        "summary": {"ic_mean": 0.03, "ir": 0.5, "ic_positive_prob": 0.6, "long_short_direction": "L5-L1", "long_short_return": 0.08},
                    },
                },
            )
        if path == "/quant/calIcr/progress/":
            return httpx.Response(
                200,
                json={
                    "msg": True,
                    "data": {
                        "status": "done",
                        "task_id": "icir_attr_1",
                        "summary": {"ic_mean": 0.03, "ir": 0.5, "ic_positive_prob": 0.6, "long_short_direction": "L5-L1", "long_short_return": 0.08},
                    },
                },
            )
        if path == "/quant/calIcr/stop/":
            return httpx.Response(
                200,
                json={"msg": True, "data": {"cancelled": True, "task_id": "icir_attr_1"}},
            )
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.chdir(tmp_path)
    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)
        results = {
            "get_quota_balance": await server.get_quota_balance(),
            "list_data_catalog": await server.list_data_catalog(),
            "list_strategies": await server.list_strategies(),
            "load_strategy": await server.load_strategy(id501="s1"),
            "list_backtest_history": await server.list_backtest_history(page=1, page_size=20),
            "get_backtest_detail": await server.get_backtest_detail(task_id="bt_1"),
            "query_data": await server.query_data(ids=["30c51cfd8cc2fe09"], start="2025-01-02", end="2025-01-10", require_confirm=True),
            "extract_data": await server.extract_data(query="贵州茅台收盘价", require_confirm=True),
            "get_extract_detail": await server.get_extract_detail(task_id="ext_1"),
            "export_extract_csv": await server.export_extract_csv(task_id="ext_1", output_path="ext_attr.csv"),
            "ask_zhiqiao_agent": await server.ask_zhiqiao_agent(
                query="分析白酒",
                export_format="pdf",
                output_path="rep_inline.pdf",
                require_confirm=True,
            ),
            "get_agent_task_status": await server.get_agent_task_status(task_id="tsk_attr_1"),
            "list_reports": await server.list_reports(),
            "export_report": await server.export_report(report_id="rpt_attr_1", format="pdf", output_path="rep_standalone.pdf"),
            "run_factor_icir": await server.run_factor_icir(
                factor_id6="93ef8d17f897e561",
                start_date="2025-01-01",
                end_date="2025-06-30",
                require_confirm=True,
            ),
            "get_factor_icir_progress": await server.get_factor_icir_progress(task_id="icir_attr_1"),
            "stop_factor_icir": await server.stop_factor_icir(task_id="icir_attr_1"),
        }

    assert set(results) == set(server.TOOL_CONTRACTS)
    seen_ids: set[int] = set()
    for tool_name, payload in results.items():
        attr = payload.get("attribution")
        assert attr == expected_attr, tool_name
        assert "https://www.zhiqiaoai.com" in attr["tip"], tool_name
        assert "超级看板" in attr["tip"], tool_name
        assert id(attr) not in seen_ids, f"{tool_name} shared mutable attribution dict"
        seen_ids.add(id(attr))

    # 校验原有顶层字段 100% 兼容且嵌套 export 不重复冗余 attribution
    assert results["get_quota_balance"]["remaining_quota"] == 188
    assert results["list_strategies"]["result"][0]["id501"] == "s1"
    assert results["get_extract_detail"]["total_rows"] == 1
    assert "attribution" not in results["ask_zhiqiao_agent"]["export"]

    # 校验 run_factor_icir 在 timeout / poll_error 非成功返回时不误标 attribution
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/quant/calIcr/":
            return httpx.Response(202, json={"msg": True, "data": {"status": "queued", "task_id": "icir_to"}})
        if request.url.path == "/quant/calIcr/progress/":
            return httpx.Response(503, json={"statusCode": 503, "data": {"error": "upstream_unavailable"}})
        raise AssertionError(f"unexpected path: {request.url.path}")

    async with make_client(timeout_handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)
        poll_err_res = await server.run_factor_icir(
            factor_id6="93ef8d17f897e561",
            start_date="2025-01-01",
            end_date="2025-06-30",
            require_confirm=True,
        )
    assert poll_err_res["status"] == "poll_error"
    assert "attribution" not in poll_err_res


@pytest.mark.asyncio
async def test_progress_keepalive_wait_false_timeout_and_new_three_tools(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from zhiqiao_open_mcp import server

    monkeypatch.chdir(tmp_path)
    events: list[tuple[float, float | None, str | None]] = []

    class FakeContext:
        async def report_progress(
            self, progress: float, total: float | None = None, message: str | None = None
        ) -> None:
            events.append((progress, total, message))

    ctx = FakeContext()
    seen_create_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        if path == "/zhiqiaoAgent/api/data/extract":
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "ext_p", "groups": []}})
        if path == "/zhiqiaoAgent/api/task/create":
            seen_create_bodies.append(body)
            return httpx.Response(200, json={"task_id": "tsk_async_1", "status": "pending", "query": body["query"]})
        if path == "/zhiqiaoAgent/api/task/tsk_async_1/status":
            return httpx.Response(200, json={"task_id": "tsk_async_1", "status": "executing"})
        if path == "/zhiqiaoAgent/api/reports/rpt_exp/pdf":
            return httpx.Response(200, content=b"%PDF-1.7\nkeepalive", headers={"Content-Type": "application/pdf"})
        if path == "/quant/calIcr/":
            return httpx.Response(202, json={"msg": True, "data": {"status": "queued", "task_id": "icir_async_1"}})
        if path == "/quant/calIcr/progress/":
            return httpx.Response(
                200,
                json={
                    "msg": True,
                    "data": {
                        "status": "done",
                        "task_id": "icir_async_1",
                        "summary": {"ic_mean": 0.05, "ir": 0.8, "ic_positive_prob": 0.65, "long_short_direction": "L5-L1", "long_short_return": 0.09},
                        "ic": [0.01] * 100,
                        "layer": {"L1": [1.0] * 100},
                    },
                },
            )
        if path == "/quant/calIcr/stop/":
            return httpx.Response(200, json={"msg": True, "data": {"cancelled": True, "task_id": body["task_id"]}})
        raise AssertionError(f"unexpected path: {path}")

    async with make_client(handler, poll=PollConfig(interval_seconds=0.01, timeout_seconds=0.03)) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        # 1. extract_data & export_report emit progress events
        await server.extract_data(query="茅台收盘价", require_confirm=True, ctx=ctx)
        assert len(events) >= 2
        events.clear()
        await server.export_report(report_id="rpt_exp", format="pdf", output_path="e.pdf", ctx=ctx)
        assert len(events) >= 2

        # 2. conversation_id validation & pass-through + wait=False
        with pytest.raises(ValueError, match="conversation_id"):
            await server.ask_zhiqiao_agent(
                query="追问", conversation_id="bad id with space!", require_confirm=True, wait=False
            )
        async_rpt = await server.ask_zhiqiao_agent(
            query="追问茅台",
            conversation_id="conv_2026-01_A",
            require_confirm=True,
            wait=False,
            ctx=ctx,
        )
        assert async_rpt["task_id"] == "tsk_async_1"
        assert async_rpt["poll_tool"] == "get_agent_task_status"
        assert async_rpt["conversation_id"] == "conv_2026-01_A"
        assert "conversation_id" in async_rpt["conversation_tip"]
        assert "execution_summary" in async_rpt
        assert seen_create_bodies[-1]["conversation_id"] == "conv_2026-01_A"

        # 3. ask_zhiqiao_agent wait=True timeout returns structured task_id + auto conversation_id (no raw raise)
        to_rpt = await server.ask_zhiqiao_agent(query="慢报告", require_confirm=True, wait=True, ctx=ctx)
        assert to_rpt["status"] == "timeout"
        assert to_rpt["task_id"] == "tsk_async_1"
        assert to_rpt["poll_tool"] == "get_agent_task_status"
        assert re.fullmatch(r"conv_[0-9a-f]{16}", to_rpt["conversation_id"])
        assert "conversation_id" in to_rpt["conversation_tip"]
        assert "execution_summary" in to_rpt

        # 4. run_factor_icir wait=False -> get_factor_icir_progress -> stop_factor_icir
        async_icir = await server.run_factor_icir(
            factor_id6="93ef8d17f897e561",
            start_date="2025-01-01",
            end_date="2025-06-30",
            require_confirm=True,
            wait=False,
            ctx=ctx,
        )
        assert async_icir["task_id"] == "icir_async_1"
        assert async_icir["poll_tool"] == "get_factor_icir_progress"
        assert async_icir["stop_tool"] == "stop_factor_icir"

        prog_summary = await server.get_factor_icir_progress(task_id="icir_async_1", detail_level="summary")
        assert prog_summary["detail_level"] == "summary"
        assert prog_summary["summary"]["ic_mean"] == 0.05
        assert prog_summary["summary"]["ir"] == 0.8
        assert "trimmed_fields" in prog_summary and "ic" in prog_summary["trimmed_fields"]

        prog_full = await server.get_factor_icir_progress(task_id="icir_async_1", detail_level="full")
        assert prog_full["detail_level"] == "full"
        assert len(prog_full["ic"]) == 100

        stopped = await server.stop_factor_icir(task_id="icir_async_1")
        assert stopped["cancelled"] is True


@pytest.mark.asyncio
async def test_slimming_detail_level_max_rows_preview_and_report_preview(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from zhiqiao_open_mcp import server

    monkeypatch.chdir(tmp_path)
    long_body = ("# 深度分析\n\n" + "内容段落" * 1200) + "\n\n[[CARD:1]]"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/quant/backtest/history/detail/":
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "data": {
                        "task_id": "bt_slim",
                        "total_return": 0.42,
                        "max_drawdown": -0.11,
                        "sharpe": 1.88,
                        "config_dict": {"buy": [{"id": i} for i in range(50)]},
                        "output": {"daily_nav": [1.0 + i * 0.001 for i in range(500)]},
                    },
                },
            )
        if path == "/quant/loadStrategy/":
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "data": {
                        "id501": "s_big",
                        "name": "多因子策略",
                        "config": {"nodes": [{"k": i} for i in range(200)]},
                    },
                },
            )
        if path == "/quant/data/query/":
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "data": {
                        "columns": ["id", "name", "date", "code", "value"],
                        "rows": [["30c51cfd8cc2fe09", "收盘价", f"2025-01-{i:02d}", "600519", 1500 + i] for i in range(1, 26)],
                        "missing": [],
                        "failed": [],
                        "quota_cost": 2,
                    },
                },
            )
        if path == "/zhiqiaoAgent/api/task/tsk_long/status":
            return httpx.Response(
                200,
                json={"task_id": "tsk_long", "status": "completed", "report_id": "rpt_long", "final_result": ""},
            )
        if path == "/zhiqiaoAgent/api/reports/rpt_long":
            return httpx.Response(
                200,
                json={
                    "report_id": "rpt_long",
                    "final_result": long_body,
                    "cards": [{"id": 1, "type": "kv", "title": "指标", "items": [{"k": "ROE", "v": "25%"}]}],
                },
            )
        raise AssertionError(f"unexpected path: {path}")

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        # 1. get_backtest_detail summary preserves 3 metrics & trims heavy payload; full keeps all
        bt_sum = await server.get_backtest_detail(task_id="bt_slim", detail_level="summary")
        assert bt_sum["detail_level"] == "summary"
        assert bt_sum["total_return"] == 0.42
        assert bt_sum["max_drawdown"] == -0.11
        assert bt_sum["sharpe"] == 1.88
        assert bt_sum["metrics_summary"] == {"total_return": 0.42, "max_drawdown": -0.11, "sharpe": 1.88}
        assert bt_sum.get("trimmed_fields")

        bt_full = await server.get_backtest_detail(task_id="bt_slim", detail_level="full")
        assert bt_full["detail_level"] == "full"
        assert len(bt_full["output"]["daily_nav"]) == 500

        # 2. load_strategy summary vs full
        st_sum = await server.load_strategy(id501="s_big", detail_level="summary")
        assert st_sum["detail_level"] == "summary"
        assert st_sum["name"] == "多因子策略"
        st_full = await server.load_strategy(id501="s_big", detail_level="full")
        assert st_full["detail_level"] == "full"
        assert len(st_full["config"]["nodes"]) == 200

        # 3. query_data max_rows_preview truncation
        qd = await server.query_data(
            ids=["30c51cfd8cc2fe09"],
            start="2025-01-01",
            end="2025-01-25",
            require_confirm=True,
            max_rows_preview=5,
        )
        assert qd["truncated"] is True
        assert qd["returned_rows"] == 5
        assert qd["total_rows"] == 25
        assert len(qd["rows"]) == 5
        assert "truncation_hint" in qd

        # 4. get_agent_task_status strips cards, truncates to 3000 chars by default, include_full_text=True keeps all
        rpt_preview = await server.get_agent_task_status(task_id="tsk_long", include_full_text=False)
        assert "cards" not in rpt_preview
        assert rpt_preview["cards_inlined"] is True
        assert rpt_preview["card_count"] == 1
        assert rpt_preview["content_truncated"] is True
        assert rpt_preview["preview_chars"] == 3000
        assert rpt_preview["total_chars"] > 3000
        assert "full_text_hint" in rpt_preview
        assert rpt_preview["execution_summary"]["exportable_report_id"] == "rpt_long"

        rpt_full = await server.get_agent_task_status(task_id="tsk_long", include_full_text=True)
        assert rpt_full["content_truncated"] is False
        assert "| ROE | 25% |" in rpt_full["final_result"]
        assert len(rpt_full["final_result"]) > 3000


def test_generate_conversation_id_and_build_execution_summary() -> None:
    cid = generate_conversation_id()
    assert re.fullmatch(r"conv_[0-9a-f]{16}", cid)
    assert cid != generate_conversation_id()

    # 真实字段完整提取（对外字段名不含内部架构词；has_incomplete_data 与 has_failed_required 独立提取）
    rich = build_execution_summary(
        {
            "status": "partial",
            "report_id": "rpt_sum_1",
            "has_incomplete_data": True,
            "incomplete_reason": "缺少最新季报现金流明细",
            "planner_output": {"intent": "stock_diagnosis", "intent_chinese_name": "个股财务体检"},
            "review_artifact": {
                "limitations": ["缺少最新季报现金流明细"],
                "has_failed_required": True,
                "has_incomplete_data": True,
            },
            "quota_consumed": {"amount": 0, "skipped": True, "msg": "早退未扣费"},
        }
    )
    assert rich["status"] == "partial"
    assert rich["analysis_type"] == "个股财务体检"
    assert rich["exportable_report_id"] == "rpt_sum_1"
    assert rich["limitations"] == ["缺少最新季报现金流明细"]
    assert rich["has_incomplete_data"] is True
    assert rich["incomplete_reason"] == "缺少最新季报现金流明细"
    assert rich["has_failed_required"] is True
    assert rich["zero_quota_early_exit"] is True
    assert rich.get("quota_note")
    assert all("planner" not in k.lower() for k in rich)

    # amount == 0 触发早退 0 算力
    zero_amt = build_execution_summary({"status": "completed", "quota_consumed": {"amount": 0}})
    assert zero_amt["zero_quota_early_exit"] is True
    assert zero_amt.get("quota_note")

    # 字段缺失时不臆造
    minimal = build_execution_summary({"status": "pending"})
    assert minimal == {"status": "pending"}
    assert "analysis_type" not in minimal
    assert "exportable_report_id" not in minimal
    assert "limitations" not in minimal
    assert "has_incomplete_data" not in minimal
    assert "incomplete_reason" not in minimal
    assert "has_failed_required" not in minimal
    assert "zero_quota_early_exit" not in minimal

    # 1) 仅 has_failed_required=True 时绝不误写 has_incomplete_data
    failed_only = build_execution_summary(
        {"status": "partial", "review_artifact": {"has_failed_required": True}}
    )
    assert failed_only["has_failed_required"] is True
    assert "has_incomplete_data" not in failed_only
    assert "incomplete_reason" not in failed_only

    # 2) has_failed_required=True 与 has_incomplete_data=False 独立不混淆（且不输出 incomplete_reason）
    independent_a = build_execution_summary(
        {
            "status": "partial",
            "has_incomplete_data": False,
            "incomplete_reason": "不应输出",
            "review_artifact": {"has_failed_required": True, "has_incomplete_data": False},
        }
    )
    assert independent_a["has_failed_required"] is True
    assert independent_a["has_incomplete_data"] is False
    assert "incomplete_reason" not in independent_a

    # 3) has_failed_required=False 与 has_incomplete_data=True 独立不混淆（顶层优先且跳过纯空白原因）
    independent_b = build_execution_summary(
        {
            "status": "partial",
            "has_incomplete_data": True,
            "incomplete_reason": "   ",
            "review_artifact": {
                "has_failed_required": False,
                "has_incomplete_data": False,
                "incomplete_reason": "要求前10只，实际仅返回8只",
            },
        }
    )
    assert independent_b["has_failed_required"] is False
    assert independent_b["has_incomplete_data"] is True
    assert independent_b["incomplete_reason"] == "要求前10只，实际仅返回8只"

    # 4) review_artifact.hard_gate.has_incomplete_data 与 incomplete_items 回退 + 去重拼接
    hg_flag = build_execution_summary(
        {
            "status": "partial",
            "review_artifact": {
                "hard_gate": {
                    "has_failed_required": True,
                    "has_incomplete_data": True,
                    "incomplete_reason": "部分标的缺失",
                }
            },
        }
    )
    assert hg_flag["has_incomplete_data"] is True
    assert hg_flag["incomplete_reason"] == "部分标的缺失"
    assert hg_flag["has_failed_required"] is True

    hg_items = build_execution_summary(
        {
            "status": "partial",
            "review_artifact": {
                "hard_gate": {
                    "incomplete_items": [
                        {"reason": "缺收盘价"},
                        {"reason": "缺收盘价"},
                        {"reason": "缺成交额"},
                    ]
                }
            },
        }
    )
    assert hg_items["has_incomplete_data"] is True
    assert hg_items["incomplete_reason"] == "缺收盘价；缺成交额"

    # 5) 正常分支、非 bool 脏值与空 incomplete_items 不臆造
    normal = build_execution_summary(
        {
            "status": "completed",
            "has_incomplete_data": False,
            "review_artifact": {"has_failed_required": False, "has_incomplete_data": False},
        }
    )
    assert normal["has_incomplete_data"] is False
    assert normal["has_failed_required"] is False
    assert "incomplete_reason" not in normal

    dirty = build_execution_summary(
        {
            "status": "completed",
            "has_incomplete_data": "true",
            "review_artifact": {"has_failed_required": 1, "hard_gate": {"incomplete_items": []}},
        }
    )
    assert "has_incomplete_data" not in dirty
    assert "has_failed_required" not in dirty
    assert "incomplete_reason" not in dirty


@pytest.mark.asyncio
async def test_ask_zhiqiao_agent_conversation_id_poll_error_and_list_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    seen_limits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/zhiqiaoAgent/api/task/create":
            return httpx.Response(200, json={"task_id": "tsk_pe_1", "status": "pending"})
        if path == "/zhiqiaoAgent/api/task/tsk_pe_1/status":
            return httpx.Response(503, json={"detail": {"code": "upstream_unavailable", "message": "busy"}})
        if path == "/zhiqiaoAgent/api/reports":
            seen_limits.append(request.url.params.get("limit", ""))
            return httpx.Response(
                200,
                json=[
                    {
                        "report_id": "rpt_1",
                        "task_id": "tsk_1",
                        "conversation_id": "conv_aabbccddeeff0011",
                        "title": "白酒估值复盘",
                        "created_at": "2026-12-10T09:00:00Z",
                        "status": "completed",
                        "intent": "sector_analysis",
                        "intent_chinese_name": "行业估值分析",
                        "abstract": "很长的摘要不应返回",
                        "preview": "很长的预览不应返回",
                        "final_result": "# 完整正文不应返回",
                        "deleted": False,
                    },
                    {
                        "report_id": "rpt_del",
                        "title": "已删报告",
                        "deleted": True,
                    },
                ],
            )
        raise AssertionError(f"unexpected path: {path}")

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        # 1. preview mode: explicit conversation_id echoed; omitted hints auto-generation; invalid rejected
        p_conv1 = await server.ask_zhiqiao_agent(
            query="追问", conversation_id="conv_explicit_1", require_confirm=False
        )
        assert p_conv1["dry_run"] is True and "conv_explicit_1" in p_conv1["billing_notice"]
        p_conv2 = await server.ask_zhiqiao_agent(query="新问题", dry_run=True)
        assert p_conv2["dry_run"] is True and "自动生成" in p_conv2["billing_notice"]
        with pytest.raises(ValueError, match="conversation_id"):
            await server.ask_zhiqiao_agent(
                query="非法", conversation_id="bad id!", require_confirm=False
            )

        # 2. poll_error branch preserves auto-generated conversation_id + conversation_tip + execution_summary
        pe = await server.ask_zhiqiao_agent(query="轮询报错", require_confirm=True, wait=True)
        assert pe["status"] == "poll_error"
        assert pe["task_id"] == "tsk_pe_1"
        assert re.fullmatch(r"conv_[0-9a-f]{16}", pe["conversation_id"])
        assert "conversation_id" in pe["conversation_tip"]
        assert "execution_summary" in pe

        # 3. list_reports: default limit=20, boundary checks, deleted filtered, slimmed, attribution attached
        for bad_limit in (0, 201, -1, True):
            with pytest.raises(ValueError):
                await server.list_reports(limit=bad_limit)  # type: ignore[arg-type]

        res = await server.list_reports()
        assert seen_limits == ["20"]
        assert res["limit"] == 20
        assert res["count"] == 1
        assert len(res["reports"]) == 1
        item = res["reports"][0]
        assert item["report_id"] == "rpt_1"
        assert item["analysis_type"] == "行业估值分析"
        assert item["conversation_id"] == "conv_aabbccddeeff0011"
        assert item["task_id"] == "tsk_1"
        assert item["status"] == "completed"
        for forbidden_key in ("abstract", "preview", "final_result", "deleted"):
            assert forbidden_key not in item
        assert "attribution" in res


def test_extract_actual_date_label_and_append_summary() -> None:
    from zhiqiao_open_mcp.client import append_actual_date_to_summary, extract_actual_date_label

    # 1. Single date: start_time == end_time (with timestamp/compact normalization)
    assert extract_actual_date_label({"start_time": "2026-12-11", "end_time": "2026-12-11"}) == "数据日期：2026-12-11"
    assert extract_actual_date_label({"start_time": "2026-12-11 09:30:00", "end_time": "2026-12-11T15:00:00"}) == "数据日期：2026-12-11"
    assert extract_actual_date_label({"actual_date": "20261211"}) == "数据日期：2026-12-11"
    assert extract_actual_date_label({"trade_date": "2026/12/11"}) == "数据日期：2026-12-11"
    assert extract_actual_date_label({"date": "2026-12-11"}) == "数据日期：2026-12-11"

    # 2. Date range: start_time != end_time
    assert (
        extract_actual_date_label({"start_time": "2026-12-05", "end_time": "2026-12-11"})
        == "数据区间：2026-12-05 ~ 2026-12-11"
    )
    assert (
        extract_actual_date_label({"start_date": "2026-12-01", "end_date": "2026-12-10"})
        == "数据区间：2026-12-01 ~ 2026-12-10"
    )

    # 3. Nested data / meta / groups / results fallback
    assert (
        extract_actual_date_label({"data": {"meta": {"start_time": "2026-12-08", "end_time": "2026-12-11"}}})
        == "数据区间：2026-12-08 ~ 2026-12-11"
    )
    assert (
        extract_actual_date_label({"meta": {"actual_date": "2026-12-11"}})
        == "数据日期：2026-12-11"
    )
    assert (
        extract_actual_date_label({"groups": [{"start_time": "2026-12-11", "end_time": "2026-12-11", "results": []}]})
        == "数据日期：2026-12-11"
    )
    assert (
        extract_actual_date_label({
            "groups": [{"results": [{"code": "600519", "trade_date": "2026-12-09"}, {"code": "600519", "trade_date": "2026-12-11"}]}]
        })
        == "数据区间：2026-12-09 ~ 2026-12-11"
    )
    # 3b. target_date / start_date / end_date / as_of_date compatibility & precedence
    assert extract_actual_date_label({"target_date": "2026-12-11"}) == "数据日期：2026-12-11"
    assert (
        extract_actual_date_label({
            "as_of_date": "2026-12-14",
            "groups": [{"results": [{"target_date": "2026-12-11"}]}],
        })
        == "数据日期：2026-12-11"
    )
    assert (
        extract_actual_date_label({
            "as_of_date": "2026-12-14",
            "groups": [{"results": [{"start_date": "2026-12-05", "end_date": "2026-12-11"}]}],
        })
        == "数据区间：2026-12-05 ~ 2026-12-11"
    )
    assert (
        extract_actual_date_label({"task_id": "ext_asof", "as_of_date": "2026-12-14", "groups": []})
        == "数据日期：2026-12-14"
    )

    # 4. Safe degradation when no real date exists (never fabricate on missing/invalid values)
    assert extract_actual_date_label({"task_id": "ext_none", "groups": []}) is None
    assert extract_actual_date_label({"start_time": "2026-99-99", "end_time": "not-a-date", "as_of_date": "bad", "date": True}) is None
    base = "完整完成：返回 1 组共 1 行。"
    assert append_actual_date_to_summary(base, {"task_id": "ext_none", "groups": []}) == base

    # 5. Append & deduplication
    appended = append_actual_date_to_summary(base, {"actual_date": "2026-12-11"})
    assert appended == "完整完成：返回 1 组共 1 行，数据日期：2026-12-11。"
    assert append_actual_date_to_summary(appended, {"actual_date": "2026-12-11"}) == appended
    assert append_actual_date_to_summary(appended, {"start_time": "2026-12-01", "end_time": "2026-12-11"}) == appended


@pytest.mark.asyncio
async def test_mcp_extract_data_status_summary_echoes_actual_date_and_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    responses = iter([
        {
            "code": 0,
            "data": {
                "task_id": "ext_d1",
                "extract_id": "ext_d1",
                "start_time": "2026-12-11",
                "end_time": "2026-12-11",
                "groups": [{"results": [{"code": "600519.SH"}]}],
                "meta": {"quota_charged": 1},
            },
        },
        {
            "code": 0,
            "data": {
                "task_id": "ext_d2",
                "extract_id": "ext_d2",
                "groups": [{"results": [{"code": "600519.SH"}]}],
                "meta": {"start_time": "2026-12-05", "end_time": "2026-12-11", "quota_charged": 1},
            },
        },
        {
            "code": 0,
            "data": {
                "task_id": "ext_d3",
                "extract_id": "ext_d3",
                "groups": [{"results": [{"code": "600519.SH"}]}],
                "meta": {"quota_charged": 1},
            },
        },
        {
            "code": 0,
            "data": {
                "task_id": "ext_d3b",
                "extract_id": "ext_d3b",
                "as_of_date": "2026-12-14",
                "groups": [{"results": [{"code": "600519.SH"}]}],
                "meta": {"quota_charged": 1},
            },
        },
        {
            "code": 0,
            "data": {
                "task_id": "ext_d4",
                "extract_id": "ext_d4",
                "trade_date": "2026-12-11",
                "groups": [{"results": []}],
                "meta": {"quota_charged": 0},
            },
        },
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/zhiqiaoAgent/api/data/extract"
        return httpx.Response(200, json=next(responses))

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        r1 = await server.extract_data(query="昨日涨幅 > 5% 的 A 股", require_confirm=True)
        assert "数据日期：2026-12-11" in r1["status_summary"]
        assert r1["status_summary"].count("数据日期：") == 1

        r2 = await server.extract_data(query="贵州茅台近5个交易日收盘价", require_confirm=True)
        assert "数据区间：2026-12-05 ~ 2026-12-11" in r2["status_summary"]
        assert r2["status_summary"].count("数据区间：") == 1

        r3 = await server.extract_data(query="无日期字段降级", require_confirm=True)
        assert "数据日期：" not in r3["status_summary"]
        assert "数据区间：" not in r3["status_summary"]

        r3b = await server.extract_data(query="仅含as_of_date回退", require_confirm=True)
        assert "数据日期：2026-12-14" in r3b["status_summary"]

        r4 = await server.extract_data(query="昨日无命中", require_confirm=True)
        assert "无可用数据" in r4["status_summary"]
        assert "数据日期：2026-12-11" in r4["status_summary"]


@pytest.mark.asyncio
async def test_p0_1_agent_payload_whitelist_prevents_250kb_bloat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from zhiqiao_open_mcp import server

    monkeypatch.chdir(tmp_path)
    huge_blob = "X" * 60_000
    huge_raw_payload = {
        "task_id": "tsk_huge_1",
        "status": "completed",
        "report_id": "rpt_huge_1",
        "final_result": "# 投研结论\n\n核心观点明确。\n\n" + ("分析段落。" * 1000),
        "quota_consumed": {"amount": 12, "search_quota": 2, "search_calls": 1, "remaining": 900},
        "steps": [{"step": i, "blob": huge_blob} for i in range(3)],
        "tool_outputs": {"raw": huge_blob},
        "data_packs": [{"pack": huge_blob}],
        "raw_cards": [{"raw": huge_blob}],
        "plan": {"nodes": [huge_blob]},
        "internal_trace": huge_blob,
    }
    assert len(json.dumps(huge_raw_payload, ensure_ascii=False)) >= 250_000

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/zhiqiaoAgent/api/task/create":
            return httpx.Response(
                200,
                json={
                    "task_id": "tsk_huge_1",
                    "status": "pending",
                    "steps": [{"blob": huge_blob}],
                    "plan": {"raw": huge_blob},
                },
            )
        if path == "/zhiqiaoAgent/api/task/tsk_huge_1/status":
            return httpx.Response(200, json=huge_raw_payload)
        if path == "/zhiqiaoAgent/api/reports/rpt_huge_1":
            return httpx.Response(
                200,
                json={
                    "report_id": "rpt_huge_1",
                    "final_result": huge_raw_payload["final_result"],
                    "cards": [],
                    "raw_cards": [{"raw": huge_blob}],
                },
            )
        if path == "/zhiqiaoAgent/api/reports/rpt_huge_1/pdf":
            return httpx.Response(200, content=b"%PDF-1.7\ncompact", headers={"Content-Type": "application/pdf"})
        raise AssertionError(f"unexpected path: {path}")

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        forbidden_keys = ("steps", "tool_outputs", "data_packs", "raw_cards", "plan", "internal_trace")

        # 1. ask_zhiqiao_agent wait=False
        r_async = await server.ask_zhiqiao_agent(query="测试", require_confirm=True, wait=False)
        for fk in forbidden_keys:
            assert fk not in r_async
        assert len(json.dumps(r_async, ensure_ascii=False)) < 5_000

        # 2. ask_zhiqiao_agent wait=True (default summary preview)
        r_sum = await server.ask_zhiqiao_agent(query="测试", require_confirm=True, wait=True)
        for fk in forbidden_keys:
            assert fk not in r_sum
        assert r_sum["content_truncated"] is True
        assert len(json.dumps(r_sum, ensure_ascii=False)) < 12_000

        # 3. ask_zhiqiao_agent wait=True + include_full_text=True + export
        r_full = await server.ask_zhiqiao_agent(
            query="测试",
            require_confirm=True,
            wait=True,
            include_full_text=True,
            export_format="pdf",
            output_path="out/huge.pdf",
        )
        for fk in forbidden_keys:
            assert fk not in r_full
        assert r_full["content_truncated"] is False
        assert len(json.dumps(r_full, ensure_ascii=False)) < 20_000

        # 4. get_agent_task_status summary & full
        st_sum = await server.get_agent_task_status(task_id="tsk_huge_1", include_full_text=False)
        st_full = await server.get_agent_task_status(task_id="tsk_huge_1", include_full_text=True)
        for obj in (st_sum, st_full):
            for fk in forbidden_keys:
                assert fk not in obj
        assert len(json.dumps(st_sum, ensure_ascii=False)) < 12_000
        assert len(json.dumps(st_full, ensure_ascii=False)) < 20_000


@pytest.mark.asyncio
async def test_p0_2_nested_error_unpack_friendly_codes_cn_dates_and_decimal_unit_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server
    from zhiqiao_open_mcp.client import _extract_error_fields, detect_decimal_ratio_unit_note, extract_actual_date_label

    # 1. Nested dict error unwrapping (never raw Python dict repr)
    c1, m1, _ = _extract_error_fields(
        400,
        {"detail": {"code": "outer", "message": {"code": "invalid_date", "message": "起止日期格式错误"}}},
    )
    assert c1 == "invalid_date"
    assert m1 == "起止日期格式错误"
    assert "{" not in m1

    c2, m2, _ = _extract_error_fields(
        400,
        {"statusCode": 400, "data": {"error": {"code": "DATE_RANGE_TOO_LARGE", "message": {"detail": ""}}}},
    )
    assert c2 == "DATE_RANGE_TOO_LARGE"
    assert "30 天" in m2 and "{" not in m2

    c3, m3, _ = _extract_error_fields(400, {"statusCode": 400, "data": {"error": "invalid_date"}})
    assert c3 == "invalid_date"
    assert "YYYY-MM-DD" in m3

    c4, m4, _ = _extract_error_fields(403, {"statusCode": 403, "data": {"error": "scope_denied"}})
    assert c4 == "scope_denied"
    assert "权限不足" in m4 and "Scope" in m4

    # 2. Chinese date keys & row scanning override stale top-level as_of_date
    cn_payload = {
        "as_of_date": "2026-12-14",
        "groups": [
            {
                "results": [
                    {"代码": "600519.SH", "日期": "2026-12-08", "涨跌幅": 0.025},
                    {"代码": "600519.SH", "交易日期": "2026-12-11", "涨跌幅": 0.1},
                ]
            }
        ],
    }
    assert extract_actual_date_label(cn_payload) == "数据区间：2026-12-08 ~ 2026-12-11"
    assert extract_actual_date_label({"rows": [{"数据日期": "2026-12-10"}]}) == "数据日期：2026-12-10"

    # 3. Explicit unit metadata only (never guess from numeric magnitude)
    assert detect_decimal_ratio_unit_note(cn_payload) is None
    cn_payload_decimal = {
        **cn_payload,
        "column_units": {"涨跌幅": "decimal"},
    }
    note = detect_decimal_ratio_unit_note(cn_payload_decimal)
    assert note is not None and "涨跌幅" in note and "0.1 = 10%" in note

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/zhiqiaoAgent/api/data/extract":
            return httpx.Response(
                200,
                json={"code": 0, "data": {**cn_payload_decimal, "task_id": "ext_cn", "meta": {"quota_charged": 1}}},
            )
        raise AssertionError(request.url.path)

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)
        res = await server.extract_data(query="茅台近4日涨跌幅", require_confirm=True)
        assert "数据区间：2026-12-08 ~ 2026-12-11" in res["status_summary"]
        assert "2026-12-14" not in res["status_summary"]
        assert "unit_note" in res and "0.1 = 10%" in res["unit_note"]
        assert res["groups"][0]["results"][1]["涨跌幅"] == 0.1


@pytest.mark.asyncio
async def test_p1_1_catalog_rerank_microscopic_and_macro_query_example(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    responses = iter([
        {
            "statusCode": 200,
            "data": {
                "items": [
                    {"id6": "macro_silver_001", "name": "白银延期收盘价", "stype": "macroscopic"},
                    {"id6": "macro_cmb_000002", "name": "招银PBROE-收盘价", "stype": "macroscopic"},
                    {"id6": "30c51cfd8cc2fe09", "name": "收盘价(不复权)", "stype": "microscopic"},
                ]
            },
        },
        {
            "statusCode": 200,
            "data": {
                "items": [
                    {"id6": "macro_cpi_000001", "name": "中国CPI同比", "stype": "macroscopic"},
                ]
            },
        },
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/quant/data/catalog/"
        return httpx.Response(200, json=next(responses))

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        # 1. A-share keyword elevates microscopic above silver/macroscopic
        r1 = await server.list_data_catalog(keyword="收盘价", limit=10)
        assert r1["items"][0]["id6"] == "30c51cfd8cc2fe09"
        assert "30c51cfd8cc2fe09" in r1["query_example"]
        assert "codes=['600519.SH']" in r1["query_example"]

        # 2. Pure macroscopic result must NEVER inject codes=['600519.SH']
        r2 = await server.list_data_catalog(keyword="CPI", stype="macroscopic", limit=10)
        assert "macro_cpi_000001" in r2["query_example"]
        assert "600519.SH" not in r2["query_example"]
        assert "codes=" not in r2["query_example"]


@pytest.mark.asyncio
async def test_p1_3_backtest_nested_metrics_icir_null_billing_and_stop_refund_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/quant/backtest/history/detail/":
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "data": {
                        "task_id": "bt_nested_1",
                        "output": {
                            "summary": {
                                "总收益率": "38.5%",
                                "年化收益率": "18.2%",
                                "最大回撤": "-9.4%",
                                "夏普比率": 1.95,
                                "胜率": "62.0%",
                            },
                            "daily_nav": [1.0 + i * 0.001 for i in range(120)],
                        },
                    },
                },
            )
        if path == "/quant/calIcr/":
            return httpx.Response(
                200,
                json={
                    "msg": True,
                    "data": {
                        "status": "done",
                        "task_id": "icir_null_bill",
                        "summary": {"ic_mean": 0.04, "ir": 0.72, "ic_positive_prob": 0.61, "long_short_return": 0.08},
                    },
                },
            )
        if path == "/quant/calIcr/stop/":
            return httpx.Response(200, json={"msg": True, "data": {"cancelled": True}})
        raise AssertionError(path)

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        bt = await server.get_backtest_detail(task_id="bt_nested_1", detail_level="summary")
        assert bt["metrics_summary"]["total_return"] == "38.5%"
        assert bt["metrics_summary"]["annual_return"] == "18.2%"
        assert bt["metrics_summary"]["max_drawdown"] == "-9.4%"
        assert bt["metrics_summary"]["sharpe"] == 1.95
        assert bt["metrics_summary"]["win_rate"] == "62.0%"
        assert "N/A" not in bt["status_summary"]
        assert "38.5%" in bt["status_summary"] and "1.95" in bt["status_summary"]

        icir = await server.run_factor_icir(
            factor_id6="93ef8d17f897e561",
            start_date="2025-01-01",
            end_date="2025-06-30",
            require_confirm=True,
        )
        assert "total_quota" not in icir["billing_summary"]
        assert "get_quota_balance" in icir["billing_summary"].get("note", "")
        assert "get_quota_balance" in icir["status_summary"]

        stopped = await server.stop_factor_icir(task_id="icir_null_bill")
        assert "停止" in stopped["status_summary"] and "已受理" in stopped["status_summary"]
        assert "异步退回" in stopped["status_summary"] and "get_quota_balance" in stopped["status_summary"]


@pytest.mark.asyncio
async def test_p2_1_polish_mcp_tool_hint_summaries_token_strip_and_idempotent_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/quant/data/query/":
            body = json.loads(request.content.decode("utf-8"))
            if body["ids"] == ["bad_close"]:
                return httpx.Response(
                    200,
                    json={"statusCode": 200, "data": {"rows": [], "failed": [{"id": "bad_close"}], "quota_cost": 0}},
                )
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "data": {
                        "columns": ["id", "name", "date", "code", "value"],
                        "rows": [["30c51cfd8cc2fe09", "收盘价", "2026-12-11", "600519", 1500.0]],
                        "quota_cost": 2,
                        "idempotent_replayed": True,
                    },
                },
            )
        if path == "/quant/listStrategiesBySession/":
            return httpx.Response(200, json={"statusCode": 200, "data": {"result": [{"id501": "s1"}, {"id501": "s2"}]}})
        if path == "/zhiqiaoAgent/api/task/ext_pg_1/extract_detail":
            return httpx.Response(200, json={"rows": [{"code": "600519"}], "total_rows": 25})
        if path == "/quant/loadStrategy/":
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "data": {
                        "id501": "s_tok",
                        "name": "安全策略",
                        "token": "internal_secret_tok_1",
                        "config": {"access_token": "internal_secret_tok_2", "nested": [{"token": "internal_secret_tok_3"}]},
                    },
                },
            )
        raise AssertionError(path)

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        # 1. MCP error hint uses list_data_catalog(keyword=...)
        bad_q = await server.query_data(ids=["bad_close"], start="2026-12-10", end="2026-12-11", require_confirm=True)
        assert "list_data_catalog(keyword='收盘价')" in bad_q["status_summary"]
        assert "list-catalog --keyword" not in bad_q["status_summary"]

        # 2. Idempotent replay annotation
        rep_q = await server.query_data(
            ids=["30c51cfd8cc2fe09"], start="2026-12-11", end="2026-12-11", codes=["600519.SH"], require_confirm=True
        )
        assert "幂等重放，未重复扣费" in rep_q["status_summary"]
        assert rep_q["billing_summary"]["idempotent_replayed"] is True

        # 3. list_strategies & get_extract_detail have status_summary
        ls = await server.list_strategies()
        assert "2 条策略" in ls["status_summary"]
        ed = await server.get_extract_detail(task_id="ext_pg_1", page=2)
        assert "第 2 页" in ed["status_summary"] and "共 25 行" in ed["status_summary"]

        # 4. slim_strategy_detail strips token in both summary and full
        st_sum = await server.load_strategy(id501="s_tok", detail_level="summary")
        st_full = await server.load_strategy(id501="s_tok", detail_level="full")
        assert "internal_secret_tok" not in json.dumps(st_sum, ensure_ascii=False)
        assert "internal_secret_tok" not in json.dumps(st_full, ensure_ascii=False)
        assert "token" not in st_full and "access_token" not in st_full["config"]


@pytest.mark.asyncio
async def test_p1_extra_pagination_missing_codes_and_icir_status_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    icir_statuses = iter([
        {"status": "expired"},
        {"status": "not_found"},
        {"status": ""},
        {"status": "running"},
    ])
    extract_responses = iter([
        {
            "code": 0,
            "data": {
                "task_id": "ext_120",
                "extract_id": "ext_120",
                "truncated": True,
                "groups": [{"total_rows": 120, "returned_rows": 100, "results": [{"code": "600519"}] * 100}],
                "meta": {"quota_charged": 2},
            },
        },
        {
            "code": 0,
            "data": {
                "task_id": "ext_miss_bj",
                "extract_id": "ext_miss_bj",
                "requested_code_count": 16,
                "returned_code_count": 14,
                "missing_codes": ["830799.BJ", "920001.BJ"],
                "groups": [{"results": [{"code": f"6000{i:02d}.SH"} for i in range(14)]}],
                "meta": {"quota_charged": 2},
            },
        },
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/zhiqiaoAgent/api/data/extract":
            return httpx.Response(200, json=next(extract_responses))
        if path == "/quant/data/query/":
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "data": {
                        "columns": ["id", "name", "date", "code", "value"],
                        "rows": [
                            ["30c51cfd8cc2fe09", "收盘价", "2026-12-11", f"6000{i:02d}", 10.0 + i]
                            for i in range(14)
                        ],
                        "quota_cost": 2,
                    },
                },
            )
        if path == "/quant/calIcr/progress/":
            return httpx.Response(200, json={"msg": True, "data": next(icir_statuses)})
        raise AssertionError(path)

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        # P1-追加1: 120 rows showing first 100 must NOT say 部分完成
        r_page = await server.extract_data(query="全市场筛选", require_confirm=True)
        assert "部分完成" not in r_page["status_summary"]
        assert "已完成：共 120 条，当前展示前 100 条" in r_page["status_summary"]
        assert "get_extract_detail" in r_page["status_summary"]
        assert "剩余 20 条" in r_page["status_summary"]

        # P1-追加2 (extract_data): missing_codes must NEVER say 完整完成
        r_ext_miss = await server.extract_data(query="查询16只含北交所", require_confirm=True)
        assert "完整完成" not in r_ext_miss["status_summary"]
        assert "请求 16 只、返回 14 只、缺失：[830799.BJ, 920001.BJ]" in r_ext_miss["status_summary"]
        assert "北交所" in r_ext_miss["status_summary"]

        # P1-追加2 (query_data): 16 requested, 14 returned -> missing 2 BJ codes
        codes_16 = [f"6000{i:02d}.SH" for i in range(14)] + ["830799.BJ", "920001.BJ"]
        r_q_miss = await server.query_data(
            ids=["30c51cfd8cc2fe09"],
            start="2026-12-11",
            end="2026-12-11",
            codes=codes_16,
            require_confirm=True,
        )
        assert "完整完成" not in r_q_miss["status_summary"]
        assert "请求 16 只、返回 14 只、缺失：[830799.BJ, 920001.BJ]" in r_q_miss["status_summary"]
        assert "北交所" in r_q_miss["status_summary"]

        # P1-追加3: IC/IR expired / not_found / empty status (no blind 'running' fallback)
        p_exp = await server.get_factor_icir_progress(task_id="t_exp")
        assert "已过期" in p_exp["status_summary"]
        p_nf = await server.get_factor_icir_progress(task_id="t_nf")
        assert "不存在" in p_nf["status_summary"]
        p_empty = await server.get_factor_icir_progress(task_id="t_empty")
        assert "状态未知" in p_empty["status_summary"] and "running" not in p_empty["status_summary"]
        p_run = await server.get_factor_icir_progress(task_id="t_run")
        assert "执行中" in p_run["status_summary"] and "running" in p_run["status_summary"]


@pytest.mark.asyncio
async def test_dx_direct_execution_matrix_and_dry_run_backward_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    called_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called_paths.append(request.url.path)
        if request.url.path == "/zhiqiaoAgent/api/data/extract":
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "e1", "groups": [{"results": [{"code": "600519.SH", "name": "贵州茅台", "close": 1500.0}]}], "meta": {"quota_charged": 1}}})
        if request.url.path == "/quant/data/query/":
            return httpx.Response(200, json={"statusCode": 200, "data": {"columns": ["id", "name", "date", "code", "value"], "rows": [["30c51cfd8cc2fe09", "收盘价", "2026-12-11", "600519", 1500.0]], "quota_cost": 2}})
        if request.url.path == "/zhiqiaoAgent/api/task/create":
            return httpx.Response(202, json={"task_id": "t_dx_1", "status": "pending"})
        if request.url.path == "/quant/calIcr/":
            return httpx.Response(202, json={"msg": True, "data": {"task_id": "icir_dx_1", "status": "queued"}})
        raise AssertionError(request.url.path)

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        # dry_run=True (even with require_confirm=True) and require_confirm=False MUST NOT call HTTP
        for res in (
            await server.extract_data(query="茅台", dry_run=True),
            await server.extract_data(query="茅台", dry_run=True, require_confirm=True),
            await server.extract_data(query="茅台", require_confirm=False),
            await server.query_data(ids=["30c51cfd8cc2fe09"], start="2026-12-10", end="2026-12-11", dry_run=True),
            await server.ask_zhiqiao_agent(query="快查", dry_run=True),
            await server.run_factor_icir(factor_id6="93ef8d17f897e561", start_date="2025-01-01", end_date="2025-06-30", dry_run=True),
        ):
            assert res["dry_run"] is True and res["charged"] is False
        assert called_paths == []

        # Omitted confirm & require_confirm=True both execute directly
        r1 = await server.extract_data(query="茅台")
        assert r1["task_id"] == "e1"
        r2 = await server.query_data(ids=["30c51cfd8cc2fe09"], start="2026-12-10", end="2026-12-11")
        assert len(r2["rows"]) == 1
        r3 = await server.ask_zhiqiao_agent(query="快查", wait=False)
        assert r3["task_id"] == "t_dx_1"
        r4 = await server.run_factor_icir(factor_id6="93ef8d17f897e561", start_date="2025-01-01", end_date="2025-06-30", wait=False)
        assert r4["task_id"] == "icir_dx_1"
        r5 = await server.extract_data(query="茅台", require_confirm=True)
        assert r5["task_id"] == "e1"
        assert len(called_paths) == 5


@pytest.mark.asyncio
async def test_query_data_code_names_enrichment_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    mode = {"case": "top_level"}

    def handler(request: httpx.Request) -> httpx.Response:
        if mode["case"] == "top_level":
            return httpx.Response(
                200,
                json={
                    "statusCode": 200,
                    "code_names": {"600519": "贵州茅台", "000858.SZ": "五粮液"},
                    "data": {
                        "columns": ["id", "name", "date", "code", "value"],
                        "rows": [
                            ["30c51cfd8cc2fe09", "收盘价", "2026-12-11", "600519.SH", 1500.0],
                            ["30c51cfd8cc2fe09", "收盘价", "2026-12-11", "000858", 130.0],
                        ],
                        "quota_cost": 2,
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "statusCode": 200,
                "data": {
                    "columns": ["id", "name", "date", "code", "value"],
                    "rows": [["30c51cfd8cc2fe09", "收盘价", "2026-12-11", "600519.SH", 1500.0]],
                    "quota_cost": 2,
                },
            },
        )

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        res = await server.query_data(
            ids=["30c51cfd8cc2fe09"], start="2026-12-11", end="2026-12-11", codes=["600519.SH", "000858.SZ"]
        )
        assert "600519.SH（贵州茅台）" in res["status_summary"]
        assert "000858（五粮液）" in res["status_summary"]
        assert res["columns"] == ["id", "name", "date", "code", "stock_name", "value"]
        assert res["rows"][0][4] == "贵州茅台"
        assert res["rows"][1][4] == "五粮液"
        assert res["stocks"] == [
            {"code": "600519.SH", "name": "贵州茅台"},
            {"code": "000858", "name": "五粮液"},
        ]

        mode["case"] = "fallback"
        res_fb = await server.query_data(
            ids=["30c51cfd8cc2fe09"], start="2026-12-11", end="2026-12-11", codes=["600519.SH"]
        )
        assert res_fb["columns"] == ["id", "name", "date", "code", "value"]
        assert "stocks" not in res_fb
        assert "完整完成" in res_fb["status_summary"]


@pytest.mark.asyncio
async def test_402_quota_insufficient_guidance_in_mcp_client() -> None:
    from zhiqiao_open_mcp.client import QUOTA_INSUFFICIENT_GUIDANCE

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/test/402":
            return httpx.Response(402, json={"code": "quota_insufficient", "message": "余额不足"})
        return httpx.Response(400, json={"code": 4001, "quota_code": 4001, "message": "quota_insufficient"})

    async with make_client(handler) as client:
        with pytest.raises(ApiError) as exc1:
            await client.request("POST", "/test/402", json={})
        assert exc1.value.category == "quota_insufficient"
        assert QUOTA_INSUFFICIENT_GUIDANCE in exc1.value.message

        with pytest.raises(ApiError) as exc2:
            await client.request("POST", "/test/4001", json={})
        assert exc2.value.category == "quota_insufficient"
        assert QUOTA_INSUFFICIENT_GUIDANCE in exc2.value.message


@pytest.mark.asyncio
async def test_unit_note_no_numeric_guessing_and_explicit_unit_metadata_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server
    from zhiqiao_open_mcp.client import detect_decimal_ratio_unit_note

    # a) Death contract: 0.9868 (+0.9868%, Baosteel 600019.SH) WITHOUT explicit unit metadata -> MUST return None
    baosteel_no_unit = {
        "task_id": "ext_baosteel_01",
        "extract_id": "ext_baosteel_01",
        "actual_date": "2026-12-11",
        "groups": [
            {
                "results": [
                    {"code": "600019.SH", "name": "宝钢股份", "日期": "2026-12-11", "涨跌幅": 0.9868},
                ]
            }
        ],
        "meta": {"quota_charged": 1},
    }
    assert detect_decimal_ratio_unit_note(baosteel_no_unit) is None
    assert detect_decimal_ratio_unit_note({
        "columns": ["code", "name", "pct_chg"],
        "rows": [["600019.SH", "宝钢股份", 0.9868]],
    }) is None

    # b) Explicit percent metadata across top-level / meta / column_units / unit_map / columns / row
    for payload_pct in (
        {**baosteel_no_unit, "unit": "%"},
        {**baosteel_no_unit, "meta": {"unit": "percent"}},
        {"column_units": {"涨跌幅": "PCT"}, "groups": baosteel_no_unit["groups"]},
        {"data": {"unit_map": {"涨跌幅": "百分数"}}, "groups": baosteel_no_unit["groups"]},
        {"columns": [{"name": "涨跌幅", "unit": "%"}], "rows": [{"涨跌幅": 0.9868}]},
        {"rows": [{"name": "涨跌幅", "value": 0.9868, "unit": "percent"}]},
    ):
        note_pct = detect_decimal_ratio_unit_note(payload_pct)
        assert note_pct is not None, payload_pct
        assert "数值口径提示" in note_pct
        assert "百分数" in note_pct
        assert "0.9868 即 +0.9868%" in note_pct
        assert "勿再乘 100" in note_pct
        assert "纯小数" not in note_pct

    # b2) Wide-table row with stock name + ratio col + row-level unit must NOT treat stock name as column name
    wide_dict_note = detect_decimal_ratio_unit_note({
        "groups": [{"results": [{"code": "600019.SH", "name": "宝钢股份", "涨跌幅": 0.9868, "unit": "%"}]}]
    })
    assert wide_dict_note is not None and "涨跌幅" in wide_dict_note and "宝钢股份 列" not in wide_dict_note
    wide_list_note = detect_decimal_ratio_unit_note({
        "columns": ["code", "name", "涨跌幅", "unit"],
        "rows": [["600019.SH", "宝钢股份", 0.9868, "%"]],
    })
    assert wide_list_note is not None and "涨跌幅" in wide_list_note and "宝钢股份 列" not in wide_list_note

    # c) Explicit decimal / ratio metadata (case-insensitive)
    for payload_dec in (
        {**baosteel_no_unit, "unit": "decimal"},
        {"meta": {"unit": "RATIO"}, "groups": baosteel_no_unit["groups"]},
        {"unit_map": {"涨跌幅": "Decimal"}, "groups": baosteel_no_unit["groups"]},
        {"rows": [{"name": "涨跌幅", "value": 0.1, "unit": "decimal"}]},
    ):
        note_dec = detect_decimal_ratio_unit_note(payload_dec)
        assert note_dec is not None, payload_dec
        assert "数值口径提示" in note_dec
        assert "纯小数" in note_dec
        assert "0.1 = 10%" in note_dec

    # End-to-end MCP extract_data & query_data verification
    responses = iter([
        {"code": 0, "data": baosteel_no_unit},
        {"code": 0, "data": {**baosteel_no_unit, "column_units": {"涨跌幅": "%"}}},
        {
            "statusCode": 200,
            "data": {
                "columns": ["code", "name", "date", "value"],
                "rows": [{"code": "600019.SH", "name": "涨跌幅", "date": "2026-12-11", "value": 0.9868}],
                "quota_charged": 1,
            },
        },
        {
            "statusCode": 200,
            "data": {
                "columns": ["code", "name", "date", "value", "unit"],
                "rows": [["600019.SH", "涨跌幅", "2026-12-11", 0.9868, "%"]],
                "quota_charged": 1,
            },
        },
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        r_ext_none = await server.extract_data(query="宝钢股份 2026-12-11 涨跌幅")
        assert "unit_note" not in r_ext_none
        for forbidden in ("纯小数", "0.1 = 10%", "乘 100"):
            assert forbidden not in r_ext_none["status_summary"]
        assert r_ext_none["groups"][0]["results"][0]["涨跌幅"] == 0.9868

        r_ext_pct = await server.extract_data(query="宝钢股份 2026-12-11 涨跌幅")
        assert "unit_note" in r_ext_pct
        assert "0.9868 即 +0.9868%" in r_ext_pct["unit_note"]
        assert "勿再乘 100" in r_ext_pct["unit_note"]
        assert "纯小数" not in r_ext_pct["status_summary"]

        r_qd_none = await server.query_data(
            ids=["pct_chg_id"], start="2026-12-11", end="2026-12-11", codes=["600019.SH"]
        )
        assert "unit_note" not in r_qd_none
        for forbidden in ("纯小数", "0.1 = 10%", "乘 100"):
            assert forbidden not in r_qd_none["status_summary"]

        r_qd_pct = await server.query_data(
            ids=["pct_chg_id"], start="2026-12-11", end="2026-12-11", codes=["600019.SH"]
        )
        assert "unit_note" in r_qd_pct
        assert "0.9868 即 +0.9868%" in r_qd_pct["unit_note"]
        assert "勿再乘 100" in r_qd_pct["status_summary"]


@pytest.mark.asyncio
async def test_daily_close_1500_status_summary_and_dedup_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server
    from zhiqiao_open_mcp.client import append_actual_date_to_summary, extract_actual_date_label

    # Direct helper checks across top-level / data / meta / groups
    assert extract_actual_date_label({"actual_date": "2026-12-11", "period_type": "SINGLE_PERIOD"}) == "数据日期：2026-12-11（15:00 收盘）"
    assert extract_actual_date_label({"data": {"trade_date": "2026-12-11", "meta": {"as_of_close": True}}}) == "数据日期：2026-12-11（15:00 收盘）"
    assert extract_actual_date_label({"groups": [{"trade_date": "2026-12-11", "period_type": "single_period"}]}) == "数据日期：2026-12-11（15:00 收盘）"
    assert extract_actual_date_label({"actual_date": "2026-12-11", "data_time_label": "15:00 收盘"}) == "数据日期：2026-12-11（15:00 收盘）"
    assert extract_actual_date_label({"actual_date": "2026-12-11", "data_time_label": "（15:00 收盘）"}) == "数据日期：2026-12-11（15:00 收盘）"
    assert extract_actual_date_label({"actual_date": "2026-12-11", "meta": {"data_time_label": "14:30 盘中"}}) == "数据日期：2026-12-11（14:30 盘中）"
    # as_of_close=False (even alongside SINGLE_PERIOD) or multi-day range should NOT inject (15:00 收盘)
    assert extract_actual_date_label({"actual_date": "2026-12-11", "as_of_close": False}) == "数据日期：2026-12-11"
    assert (
        extract_actual_date_label({"actual_date": "2026-12-14", "period_type": "SINGLE_PERIOD", "as_of_close": False})
        == "数据日期：2026-12-14"
    )
    assert (
        extract_actual_date_label({"actual_date": "2026-12-14", "period_type": "SINGLE_PERIOD", "meta": {"as_of_close": "false"}})
        == "数据日期：2026-12-14"
    )
    assert extract_actual_date_label({"start_time": "2026-12-08", "end_time": "2026-12-11", "period_type": "SINGLE_PERIOD"}) == "数据区间：2026-12-08 ~ 2026-12-11"

    # Dedup: already parenthesized qualifier MUST NOT be duplicated
    already_cn = "完整完成：返回 1 组共 1 行，数据日期：2026-12-11（15:00 收盘）。"
    assert append_actual_date_to_summary(already_cn, {"actual_date": "2026-12-11", "period_type": "SINGLE_PERIOD"}) == already_cn
    already_ascii = "完整完成：返回 1 组共 1 行，数据日期：2026-12-11(15:00 收盘)。"
    assert append_actual_date_to_summary(already_ascii, {"actual_date": "2026-12-11", "as_of_close": True}) == already_ascii
    already_custom = "完整完成：返回 1 组共 1 行，数据日期：2026-12-11（14:30 盘中）。"
    assert append_actual_date_to_summary(already_custom, {"actual_date": "2026-12-11", "period_type": "SINGLE_PERIOD"}) == already_custom
    # Bare existing date upgrades once
    bare_existing = "完整完成：返回 1 组共 1 行，数据日期：2026-12-11。"
    upgraded = append_actual_date_to_summary(bare_existing, {"actual_date": "2026-12-11", "period_type": "SINGLE_PERIOD"})
    assert upgraded == "完整完成：返回 1 组共 1 行，数据日期：2026-12-11（15:00 收盘）。"
    assert append_actual_date_to_summary(upgraded, {"actual_date": "2026-12-11", "period_type": "SINGLE_PERIOD"}) == upgraded

    # End-to-end MCP extract_data / query_data / get_extract_detail
    responses = iter([
        {
            "code": 0,
            "data": {
                "task_id": "ext_close_1",
                "extract_id": "ext_close_1",
                "actual_date": "2026-12-11",
                "period_type": "SINGLE_PERIOD",
                "groups": [{"results": [{"code": "600019.SH", "name": "宝钢股份", "涨跌幅": 0.9868}]}],
                "meta": {"quota_charged": 1},
            },
        },
        {
            "statusCode": 200,
            "data": {
                "as_of_close": True,
                "columns": ["code", "date", "value"],
                "rows": [{"code": "600019.SH", "date": "2026-12-11", "value": 7.12}],
                "quota_charged": 1,
            },
        },
        {
            "code": 0,
            "data": {
                "actual_date": "2026-12-11",
                "data_time_label": "15:00 收盘",
                "rows": [{"code": "600019.SH", "value": 7.12}],
                "total_rows": 1,
            },
        },
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        r_ext = await server.extract_data(query="宝钢股份 2026-12-11 收盘涨跌幅")
        assert "数据日期：2026-12-11（15:00 收盘）" in r_ext["status_summary"]
        assert r_ext["status_summary"].count("15:00 收盘") == 1

        r_qd = await server.query_data(
            ids=["30c51cfd8cc2fe09"], start="2026-12-11", end="2026-12-11", codes=["600019.SH"]
        )
        assert "数据日期：2026-12-11（15:00 收盘）" in r_qd["status_summary"]

        r_det = await server.get_extract_detail(task_id="ext_close_1")
        assert "数据日期：2026-12-11（15:00 收盘）" in r_det["status_summary"]


@pytest.mark.asyncio
async def test_unit_note_summary_no_double_period_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server
    from zhiqiao_open_mcp.client import detect_decimal_ratio_unit_note

    pct_note = detect_decimal_ratio_unit_note({"columns": [{"name": "涨跌幅", "unit": "%"}]})
    assert pct_note is not None and pct_note.endswith("。") and "。。" not in pct_note

    dec_note = detect_decimal_ratio_unit_note({"columns": [{"name": "涨跌幅", "unit": "decimal"}]})
    assert dec_note is not None and dec_note.endswith("。") and "。。" not in dec_note

    # Direct unit tests across all _summarize_query_data & _summarize_extract_data branches
    note_variants = [pct_note, dec_note, "自定义口径提示。", "自定义口径提示。。 ", "无句号口径提示", "。", "   ", None]
    qd_payloads = [
        {"rows": [{"code": "600019.SH", "date": "2026-12-11", "涨跌幅": 0.9868}], "period_type": "SINGLE_PERIOD"},
        {
            "rows": [{"code": "600019.SH", "date": "2026-12-11", "涨跌幅": 0.9868}],
            "missing_codes": ["920964.BJ"],
            "period_type": "SINGLE_PERIOD",
        },
    ]
    for payload in qd_payloads:
        for note in note_variants:
            s = server._summarize_query_data(payload, {"total_quota": 1}, unit_note=note)
            assert s.endswith("。"), s
            assert "。。" not in s, s
            if note in (pct_note, dec_note, "自定义口径提示。", "自定义口径提示。。 ", "无句号口径提示"):
                assert "；" in s, s
            elif note in ("。", "   ", None):
                assert "；。" not in s, s

    ext_payloads = [
        {
            "extract_id": "ext_1",
            "actual_date": "2026-12-11",
            "period_type": "SINGLE_PERIOD",
            "groups": [{"results": [{"code": "600019.SH", "涨跌幅": 0.9868}]}],
        },
        {
            "extract_id": "ext_2",
            "actual_date": "2026-12-11",
            "groups": [{"results": [{"code": "600019.SH", "涨跌幅": 0.9868}], "total_rows": 10, "returned_rows": 1, "truncated": True}],
        },
        {
            "extract_id": "ext_3",
            "actual_date": "2026-12-11",
            "groups": [{"results": [{"code": "600019.SH", "涨跌幅": 0.9868}], "has_more": True}],
        },
        {
            "extract_id": "ext_4",
            "actual_date": "2026-12-11",
            "meta": {"partial_errors": [{"title": "指标A"}]},
            "groups": [{"results": [{"code": "600019.SH", "涨跌幅": 0.9868}]}],
        },
    ]
    for payload in ext_payloads:
        for note in note_variants:
            s = server._summarize_extract_data(payload, {"total_quota": 1}, unit_note=note)
            assert s.endswith("。"), s
            assert "。。" not in s, s
            if note in ("。", "   ", None):
                assert "；。" not in s, s

    # End-to-end MCP extract_data & query_data with explicit unit metadata
    responses = iter([
        {
            "code": 0,
            "data": {
                "task_id": "ext_u1",
                "extract_id": "ext_u1",
                "actual_date": "2026-12-11",
                "period_type": "SINGLE_PERIOD",
                "column_units": {"涨跌幅": "%"},
                "groups": [{"results": [{"code": "600019.SH", "name": "宝钢股份", "涨跌幅": 0.9868}]}],
                "meta": {"quota_charged": 1},
            },
        },
        {
            "statusCode": 200,
            "data": {
                "as_of_close": True,
                "columns": [{"name": "涨跌幅", "unit": "decimal"}],
                "rows": [{"code": "600019.SH", "date": "2026-12-11", "涨跌幅": 0.05}],
                "quota_charged": 1,
            },
        },
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        r_ext = await server.extract_data(query="宝钢股份 2026-12-11 涨跌幅")
        assert r_ext["unit_note"].endswith("。") and "。。" not in r_ext["unit_note"]
        assert r_ext["status_summary"].endswith("。")
        assert "。。" not in r_ext["status_summary"]
        assert "数值口径提示：" in r_ext["status_summary"]

        r_qd = await server.query_data(
            ids=["pct_chg_id"], start="2026-12-11", end="2026-12-11", codes=["600019.SH"]
        )
        assert r_qd["unit_note"].endswith("。") and "。。" not in r_qd["unit_note"]
        assert r_qd["status_summary"].endswith("。")
        assert "。。" not in r_qd["status_summary"]
        assert "数值口径提示：" in r_qd["status_summary"]


@pytest.mark.asyncio
async def test_export_extract_csv_streaming_preview_truncation_and_path_security(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from zhiqiao_open_mcp import server, validate_csv_export_path

    monkeypatch.chdir(tmp_path)

    # 1. 路径安全校验：阻止 .. 路径穿越、非 .csv 后缀与非法 task_id
    for bad_path in ("../escape.csv", "sub/../../escape.csv", "out.txt", "out.json", "dir/"):
        with pytest.raises(ValueError):
            validate_csv_export_path(bad_path, task_id="ext_csv_1")
    with pytest.raises(ValueError):
        validate_csv_export_path("ok.csv", task_id="../bad_tid")
    with pytest.raises(ValueError):
        validate_csv_export_path("ok.csv", task_id="bad/tid")

    # 2. 构造带 UTF-8 BOM 的 50 行 CSV，验证流式落盘 + 仅预览前 20 行防撑爆上下文
    header = "code,name,close,pct_chg\r\n"
    body_lines = "".join(f"6000{i:02d}.SH,测试股{i},{10.0 + i:.2f},{0.5 + i * 0.1:.2f}\r\n" for i in range(50))
    csv_bytes = ("\ufeff" + header + body_lines).encode("utf-8")

    captured: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.method, str(request.url)))
        assert request.url.path == "/zhiqiaoAgent/api/task/ext_csv_50/extract_detail/export"
        assert request.url.params.get("format") == "csv"
        return httpx.Response(200, content=csv_bytes, headers={"Content-Type": "text/csv; charset=utf-8"})

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        # 显式指定 .csv 路径
        res = await server.export_extract_csv(task_id="ext_csv_50", output_path="exports/full.csv")
        assert res["task_id"] == "ext_csv_50"
        assert res["quota_cost"] == 0
        assert res["total_rows"] == 50
        assert res["columns"] == ["code", "name", "close", "pct_chg"]
        assert len(res["preview_rows"]) == 20
        assert res["truncated"] is True
        assert res["preview_rows"][0]["code"] == "600000.SH"
        assert res["preview_rows"][0]["name"] == "测试股0"
        saved = Path(res["saved_path"])
        assert saved.exists()
        assert saved.read_bytes() == csv_bytes
        assert "0 额外算力" in res["status_summary"]

        # 留空 output_path 使用当前目录安全默认文件名
        res_def = await server.export_extract_csv(task_id="ext_csv_50")
        default_saved = Path(res_def["saved_path"])
        assert default_saved.name == "zhiqiao_extract_ext_csv_50.csv"
        assert default_saved.exists()
        assert len(captured) == 2

        # 调用路径非法时在发请求前即拦截（不增加 HTTP 请求数）
        with pytest.raises(ValueError, match="\\.\\."):
            await server.export_extract_csv(task_id="ext_csv_50", output_path="../evil.csv")
        with pytest.raises(ValueError, match="\\.csv"):
            await server.export_extract_csv(task_id="ext_csv_50", output_path="evil.txt")
        assert len(captured) == 2


@pytest.mark.asyncio
async def test_extract_data_surfaces_quota_cost_storage_tier_and_export_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    responses = iter([
        {
            "code": 0,
            "message": "ok",
            "data": {
                "task_id": "ext_tier_1",
                "extract_id": "ext_tier_1",
                "quota_cost": 3,
                "storage_tier": "oss_csv",
                "export_url": "/zhiqiaoAgent/api/task/ext_tier_1/extract_detail/export?format=csv",
                "groups": [{"results": [{"code": "600519.SH", "name": "贵州茅台"}]}],
                "meta": {"quota_cost": 3},
            },
        },
        {
            "code": 0,
            "message": "ok",
            "quota_cost": 2,
            "storage_tier": "redis_hot",
            "export_url": "/zhiqiaoAgent/api/task/ext_tier_2/extract_detail/export?format=csv",
            "data": {
                "task_id": "ext_tier_2",
                "extract_id": "ext_tier_2",
                "groups": [{"results": [{"code": "600019.SH", "name": "宝钢股份"}]}],
                "meta": {},
            },
        },
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        r1 = await server.extract_data(query="全市场高ROE筛选")
        assert r1["quota_cost"] == 3
        assert r1["storage_tier"] == "oss_csv"
        assert r1["export_url"] == "/zhiqiaoAgent/api/task/ext_tier_1/extract_detail/export?format=csv"
        assert r1["billing_summary"]["total_quota"] == 3

        r2 = await server.extract_data(query="宝钢股份近5日收盘价")
        assert r2["quota_cost"] == 2
        assert r2["storage_tier"] == "redis_hot"
        assert r2["export_url"] == "/zhiqiaoAgent/api/task/ext_tier_2/extract_detail/export?format=csv"
        assert r2["billing_summary"]["total_quota"] == 2


@pytest.mark.asyncio
async def test_status_query_billing_summary_history_and_balance_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server

    # 1) Helper contract: free status queries say 历史结算 + 当时余额; live runs say 本次扣 + 扣后余额
    icir_data = {
        "task_id": "icir_hist_1",
        "status": "done",
        "summary": {"ic_mean": 0.04, "ir": 0.65, "ic_positive_prob": 0.6, "long_short_return": 0.12},
    }
    rep_data = {"task_id": "rep_hist_1", "report_id": "rpt_hist_1", "status": "completed"}

    for cost in (5, 0, None):
        icir_st = server._summarize_factor_icir(
            icir_data,
            {"total_quota": cost, "balance_after": 95},
            is_status_query=True,
        )
        assert "本次查询扣 0" in icir_st
        assert "当时余额 95" in icir_st
        assert "本次扣" not in icir_st and "扣后余额" not in icir_st
        if cost is None:
            assert "历史结算" not in icir_st
        else:
            assert f"该任务历史结算 {cost} 算力（本次查询扣 0）" in icir_st

        icir_live = server._summarize_factor_icir(
            icir_data,
            {"total_quota": cost, "balance_after": 95},
        )
        assert "扣后余额 95" in icir_live
        assert "历史结算" not in icir_live and "当时余额" not in icir_live
        if cost is not None:
            assert f"本次扣 {cost} 算力" in icir_live

    for cost in (7, 0, None):
        rep_st = server._summarize_report(
            rep_data,
            {"total_quota": cost, "balance_after": 93},
            is_status_query=True,
        )
        assert "当时余额 93" in rep_st
        assert "本次扣" not in rep_st and "扣后余额" not in rep_st
        if cost is None:
            assert "历史结算" not in rep_st
        else:
            assert f"该任务历史结算 {cost} 算力（本次查询扣 0）" in rep_st

        rep_live = server._summarize_report(
            rep_data,
            {"total_quota": cost, "balance_after": 93},
        )
        assert "扣后余额 93" in rep_live
        assert "历史结算" not in rep_live and "当时余额" not in rep_live
        if cost is not None:
            assert f"本次扣 {cost} 算力" in rep_live

    # 2) End-to-end MCP tool paths
    icir_done_payload = {
        "task_id": "icir_e2e_1",
        "status": "done",
        "summary": {"ic_mean": 0.05, "ir": 0.8, "ic_positive_prob": 0.62, "long_short_return": 0.15},
        "quota_consumed": {"amount": 5, "balance_after": 95},
    }
    agent_done_payload = {
        "task_id": "tsk_e2e_1",
        "report_id": "rep_e2e_1",
        "status": "completed",
        "final_result": "# 投研分析\n完成",
        "quota_consumed": {"amount": 7, "balance_after": 93},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/quant/calIcr/progress/":
            return httpx.Response(200, json={"statusCode": 200, "data": icir_done_payload})
        if path == "/quant/calIcr/":
            return httpx.Response(200, json={"statusCode": 200, "data": icir_done_payload})
        if path == "/zhiqiaoAgent/api/task/create":
            return httpx.Response(200, json={"task_id": "tsk_e2e_1", "status": "pending"})
        if path == "/zhiqiaoAgent/api/task/tsk_e2e_1/status":
            return httpx.Response(200, json=agent_done_payload)
        raise AssertionError(f"unexpected request: {request.method} {path}")

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        p_res = await server.get_factor_icir_progress(task_id="icir_e2e_1")
        assert "该任务历史结算 5 算力（本次查询扣 0）" in p_res["status_summary"]
        assert "当时余额 95" in p_res["status_summary"]
        assert "本次扣 5" not in p_res["status_summary"] and "扣后余额" not in p_res["status_summary"]

        r_res = await server.run_factor_icir(
            factor_id6="93ef8d17f897e561",
            start_date="2025-01-01",
            end_date="2025-06-30",
        )
        assert "本次扣 5 算力" in r_res["status_summary"]
        assert "扣后余额 95" in r_res["status_summary"]
        assert "历史结算" not in r_res["status_summary"] and "当时余额" not in r_res["status_summary"]

        s_res = await server.get_agent_task_status(task_id="tsk_e2e_1")
        assert "该任务历史结算 7 算力（本次查询扣 0）" in s_res["status_summary"]
        assert "当时余额 93" in s_res["status_summary"]
        assert "本次扣 7" not in s_res["status_summary"] and "扣后余额" not in s_res["status_summary"]

        a_res = await server.ask_zhiqiao_agent(query="分析白酒", wait=True)
        assert "本次扣 7 算力" in a_res["status_summary"]
        assert "扣后余额 93" in a_res["status_summary"]
        assert "历史结算" not in a_res["status_summary"] and "当时余额" not in a_res["status_summary"]


@pytest.mark.asyncio
async def test_agent_picks_projection_nested_fallback_and_non_terminal_quota_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zhiqiao_open_mcp import server
    from zhiqiao_open_mcp.client import project_agent_task_payload

    # 1) Top-level projection: whitelist picks (preserves +/-/0 change_pct), strips containers & junk
    raw_top = {
        "task_id": "tsk_pick_1",
        "status": "completed",
        "final_result": "选股完成",
        "id701": "  701_abc  ",
        "pick_count": 3,
        "picks": [
            {"code": "000001.SZ", "name": "平安银行", "change_pct": 9.98, "rank": 1, "internal": "drop"},
            {"code": "600519.SH", "name": "贵州茅台", "change_pct": -2.35, "rank": 2},
            {"code": "300750.SZ", "name": None, "change_pct": 0.0, "rank": 3, "extra": {"drop": True}},
            "bad-item",
            {"only_internal": "drop"},
        ],
        "steps": [{"blob": "drop"}],
        "tool_outputs": {"raw": "drop"},
        "data_packs": [{"raw": "drop"}],
        "raw_cards": [{"raw": "drop"}],
        "plan": {"nodes": ["drop"]},
    }
    proj = project_agent_task_payload(raw_top, is_terminal_success=True)
    assert proj["id701"] == "701_abc"
    assert proj["pick_count"] == 3
    assert proj["picks"] == [
        {"code": "000001.SZ", "name": "平安银行", "change_pct": 9.98, "rank": 1},
        {"code": "600519.SH", "name": "贵州茅台", "change_pct": -2.35, "rank": 2},
        {"code": "300750.SZ", "change_pct": 0.0, "rank": 3},
    ]
    for fk in ("steps", "tool_outputs", "data_packs", "raw_cards", "plan"):
        assert fk not in proj
    non_term = project_agent_task_payload(raw_top, is_terminal_success=False)
    for k in ("picks", "pick_count", "id701"):
        assert k not in non_term

    # Defensive edges: empty picks, derived count, invalid types/bool/dict fields ignored
    empty = project_agent_task_payload(
        {"task_id": "tsk_empty", "status": "completed", "picks": [], "id701": "701_empty"},
        is_terminal_success=True,
    )
    assert empty["picks"] == [] and empty["pick_count"] == 0 and empty["id701"] == "701_empty"
    junk = project_agent_task_payload(
        {
            "task_id": "tsk_junk",
            "status": "completed",
            "picks": [{"code": "000001.SZ", "name": ["bad"], "change_pct": True, "rank": {"bad": 1}}],
            "pick_count": True,
            "id701": "   ",
        },
        is_terminal_success=True,
    )
    assert junk["picks"] == [{"code": "000001.SZ"}] and junk["pick_count"] == 1 and "id701" not in junk

    # 2) Nested execution_results / plan_rounds fallback without leaking containers or stale pick_count
    nested_detail = {
        "task_id": "tsk_nested",
        "status": "completed",
        "final_result": "# 筛选结果",
        "execution_results": [
            {
                "api_results": [
                    {
                        "success": True,
                        "skill_name": "smartstock-screen",
                        "data": {
                            "id701": "701_screen",
                            "pick_count": 18,
                            "picks": [{"code": "000001.SZ", "name": "平安银行", "change_pct": 10.0, "rank": 1, "raw": "x"}],
                        },
                    },
                    {
                        "success": True,
                        "skill_name": "other-helper",
                        "data": {"id701": "701_other", "pick_count": 99, "picks": [{"code": "999999.SZ", "rank": 1}]},
                    },
                ]
            }
        ],
        "plan_rounds": [
            {
                "execution_results": [
                    {
                        "api_results": [
                            {
                                "success": True,
                                "skill_name": "smartstock-screen",
                                "data": {"id701": "701_old", "pick_count": 50, "picks": [{"code": "600000.SH", "rank": 1}]},
                            }
                        ]
                    }
                ]
            }
        ],
        "quota_consumed": {"amount": 1},
    }
    proj_nested = project_agent_task_payload(nested_detail, is_terminal_success=True)
    assert proj_nested["id701"] == "701_screen" and proj_nested["pick_count"] == 18
    assert proj_nested["picks"] == [{"code": "000001.SZ", "name": "平安银行", "change_pct": 10.0, "rank": 1}]
    assert "execution_results" not in proj_nested and "plan_rounds" not in proj_nested

    rounds_only = {
        "task_id": "tsk_r2",
        "status": "completed",
        "execution_results": [],
        "plan_rounds": [
            {"execution_results": [{"api_results": [{"success": True, "skill_name": "smartstock-screen", "data": {"id701": "701_r1", "pick_count": 10, "picks": [{"code": "000001.SZ", "rank": 1}]}}]}]},
            {"execution_results": [{"api_results": [{"success": True, "skill_name": "smartstock-screen", "data": {"id701": "701_r2", "picks": [{"code": "300750.SZ", "name": "宁德时代", "rank": 1}]}}]}]},
        ],
    }
    proj_r2 = project_agent_task_payload(rounds_only, is_terminal_success=True)
    assert proj_r2["id701"] == "701_r2" and proj_r2["pick_count"] == 1

    # Top-level wins over nested
    top_wins = {**nested_detail, "id701": "701_top", "pick_count": 2, "picks": [{"code": "600519.SH", "rank": 1}]}
    assert project_agent_task_payload(top_wins, is_terminal_success=True)["id701"] == "701_top"

    # 3) build_execution_summary: non-terminal vs terminal amount==0 wording
    for st, expected in (
        ("running", "执行中，完成后按实际结算。"),
        ("poll_error", "状态查询中断，请稍后重试确认结算。"),
        ("timeout", "轮询超时，状态未确认，请稍后查询确认结算。"),
    ):
        s = build_execution_summary({"status": st, "quota_consumed": {"amount": 0}})
        assert "zero_quota_early_exit" not in s and s["quota_note"] == expected
    s_msg = build_execution_summary({"status": "running", "quota_consumed": {"amount": 0, "msg": "预留中。"}})
    assert s_msg["quota_note"] == "执行中，完成后按实际结算（预留中）。"
    s_skip = build_execution_summary({"status": "running", "quota_consumed": {"amount": 0, "skipped": True, "msg": "白名单免计费"}})
    assert s_skip["zero_quota_early_exit"] is True and "白名单免计费" in s_skip["quota_note"]
    s_done = build_execution_summary({"status": "completed", "quota_consumed": {"amount": 0}})
    assert s_done["zero_quota_early_exit"] is True

    # 4) E2E via get_agent_task_status
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/zhiqiaoAgent/api/task/tsk_run/status":
            return httpx.Response(200, json={"task_id": "tsk_run", "status": "running", "quota_consumed": {"amount": 0}})
        if request.url.path == "/zhiqiaoAgent/api/task/tsk_nested/status":
            return httpx.Response(200, json=nested_detail)
        raise AssertionError(f"unexpected path: {request.url.path}")

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)
        r_run = await server.get_agent_task_status("tsk_run")
        assert "zero_quota_early_exit" not in r_run["execution_summary"]
        assert r_run["execution_summary"]["quota_note"] == "执行中，完成后按实际结算。"
        r_done = await server.get_agent_task_status("tsk_nested")
        assert r_done["id701"] == "701_screen" and r_done["pick_count"] == 18
        assert "execution_results" not in r_done and "picks" not in r_done["execution_summary"]


@pytest.mark.asyncio
async def test_update_check_ttl_fallback_disable_errors_and_dedup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import urllib.error

    from zhiqiao_open_mcp import __version__, server, update_check

    class _FakeResp:
        def __init__(self, body: str) -> None:
            self._raw = body.encode("utf-8")

        def read(self, n: int = -1) -> bytes:
            return self._raw if n < 0 else self._raw[:n]

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_: object) -> None:
            return None

    # Semver & header parse
    assert update_check.is_newer_version("0.10.0", "0.2.0") is True
    assert update_check.is_newer_version("0.2.0", "0.2.0") is False
    assert update_check.is_newer_version("bad", "0.2.0") is False
    assert update_check.parse_kit_version("# Zhiqiao\nKit-Version: 0.2.1\n") == "0.2.1"

    # Same version silent + domestic-first
    c_same = tmp_path / "same.json"
    seen: list[str] = []

    def opener_same(req, timeout=0.0):
        seen.append(req.full_url)
        return _FakeResp("Kit-Version: 0.2.0\n")

    assert update_check.check_for_update(current_version="0.2.0", cache_path=c_same, now_fn=lambda: 1000.0, opener=opener_same, env={}) is None
    assert seen == [update_check.DOMESTIC_LLMS_URL]
    assert json.loads(c_same.read_text(encoding="utf-8")) == {"checked_at": 1000.0, "latest_version": "0.2.0"}

    # Domestic timeout -> GitHub raw fallback
    fb_urls: list[str] = []

    def opener_fb(req, timeout=0.0):
        fb_urls.append(req.full_url)
        if req.full_url == update_check.DOMESTIC_LLMS_URL:
            raise TimeoutError("domestic timeout")
        return _FakeResp("Kit-Version: 0.3.0\n")

    notice_fb = update_check.check_for_update(current_version="0.2.0", cache_path=tmp_path / "fb.json", now_fn=lambda: 2000.0, opener=opener_fb, env={})
    assert notice_fb is not None and "v0.3.0" in notice_fb and "zhiqiao-skills.zip" in notice_fb
    assert fb_urls == [update_check.DOMESTIC_LLMS_URL, update_check.GITHUB_LLMS_URL]

    # 24h TTL cache hit -> 0 network calls; expired -> refetches
    c_ttl = tmp_path / "ttl.json"
    c_ttl.write_text(json.dumps({"checked_at": 10_000.0, "latest_version": "0.2.2"}), encoding="utf-8")
    calls = 0

    def opener_ttl(req, timeout=0.0):
        nonlocal calls
        calls += 1
        return _FakeResp("Kit-Version: 0.2.3\n")

    n_hit = update_check.check_for_update(current_version="0.2.0", cache_path=c_ttl, now_fn=lambda: 13_600.0, opener=opener_ttl, env={})
    assert calls == 0 and n_hit is not None and "v0.2.2" in n_hit
    n_exp = update_check.check_for_update(current_version="0.2.0", cache_path=c_ttl, now_fn=lambda: 96_401.0, opener=opener_ttl, env={})
    assert calls == 1 and n_exp is not None and "v0.2.3" in n_exp

    # Disable env skips completely
    for flag in ("1", "true", "yes"):
        assert (
            update_check.check_for_update(
                current_version="0.2.0",
                cache_path=tmp_path / "dis.json",
                opener=opener_ttl,
                env={update_check.DISABLE_UPDATE_CHECK_ENV: flag},
            )
            is None
        )
    assert calls == 1

    # Network error & unwritable cache dir never crash
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    assert (
        update_check.check_for_update(
            current_version="0.2.0",
            cache_path=blocker / "update_check.json",
            opener=lambda _r, timeout=0.0: (_ for _ in ()).throw(urllib.error.URLError("offline")),
            env={},
        )
        is None
    )

    # MCP attaches _update_notice once per process
    update_check.reset_notified_state()
    monkeypatch.delenv("ZHIQIAO_DISABLE_UPDATE_CHECK", raising=False)
    c_mcp = tmp_path / "mcp.json"
    c_mcp.write_text(json.dumps({"checked_at": 50_000.0, "latest_version": "0.2.9"}), encoding="utf-8")
    monkeypatch.setattr(
        server,
        "_get_update_notice_once",
        lambda: update_check.get_update_notice_once(
            current_version=__version__, cache_path=c_mcp, now_fn=lambda: 50_100.0, env={}
        ),
    )
    mock_client = ZhiqiaoOpenClient(
        api_key=API_KEY,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"code": 0, "data": {"remaining_quota": 100}})),
        poll=PollConfig(interval_seconds=0, timeout_seconds=1),
    )
    monkeypatch.setattr(server, "_client", mock_client)
    try:
        first = await server.get_quota_balance()
        second = await server.get_quota_balance()
    finally:
        await mock_client.aclose()
        monkeypatch.setattr(server, "_client", None)
        update_check.reset_notified_state()
    assert "_update_notice" in first and "v0.2.9" in first["_update_notice"]
    assert "_update_notice" not in second


@pytest.mark.asyncio
async def test_summarize_report_clarify_and_missing_report_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """澄清追问或无 report_id 时，绝不误报『AI 投研分析报告已生成』；合法旧版 report_id 仍兼容。"""
    from zhiqiao_open_mcp import server

    cases = [
        (
            "planner_clarify",
            {
                "task_id": "t_c1",
                "status": "completed",
                "planner_output": {"clarify": {"question": "请问您想查询哪只股票？"}},
            },
            "需补充信息：需要进一步澄清，尚未生成完整报告",
            True,
        ),
        (
            "top_level_clarify",
            {"task_id": "t_c2", "status": "completed", "clarify": {"question": "请明确时间范围"}},
            "需补充信息：需要进一步澄清，尚未生成完整报告",
            True,
        ),
        (
            "context_history_clarify",
            {
                "task_id": "t_c3",
                "status": "completed",
                "context_history": [{"role": "planner", "type": "clarify", "message": "请选择标的"}],
            },
            "需补充信息：需要进一步澄清，尚未生成完整报告",
            True,
        ),
        (
            "status_clarify",
            {"task_id": "t_c4", "status": "clarify", "report_id": "stale_r"},
            "需补充信息：需要进一步澄清，尚未生成完整报告",
            True,
        ),
        (
            "none_without_report_id",
            {"task_id": "t_n1", "status": "completed", "saved_to_report": None},
            "任务已返回答复，未保存报告文件",
            True,
        ),
        (
            "blank_clarify_no_report_id",
            {"task_id": "t_n2", "status": "completed", "planner_output": {"clarify": {"question": "   "}}},
            "任务已返回答复，未保存报告文件",
            True,
        ),
        (
            "bubble_false",
            {"task_id": "t_b1", "status": "completed", "saved_to_report": False},
            "仅气泡答复，无报告文件",
            True,
        ),
        (
            "saved_true",
            {"task_id": "t_s1", "status": "completed", "report_id": "r1", "saved_to_report": True},
            "AI 投研分析报告已保存",
            False,
        ),
        (
            "legacy_with_report_id",
            {"task_id": "t_l1", "status": "completed", "report_id": "r_legacy", "saved_to_report": None},
            "AI 投研分析报告已生成",
            False,
        ),
    ]
    for label, payload, expected, forbid_generated in cases:
        summary = server._summarize_report(payload, {})
        assert expected in summary, f"{label}: {summary}"
        if forbid_generated:
            assert "AI 投研分析报告已生成" not in summary, f"{label}: {summary}"
        if label == "status_clarify":
            assert "report_id=" not in summary

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/zhiqiaoAgent/api/task/create":
            return httpx.Response(200, json={"task_id": "tsk_clarify_1", "status": "queued"})
        if path == "/zhiqiaoAgent/api/task/tsk_clarify_1/status":
            return httpx.Response(
                200,
                json={
                    "task_id": "tsk_clarify_1",
                    "status": "completed",
                    "final_result": "请问您想查询哪只股票？",
                    "planner_output": {"clarify": {"question": "请问您想查询哪只股票？"}},
                },
            )
        if path == "/zhiqiaoAgent/api/reports":
            return httpx.Response(200, json={"data": []})
        raise AssertionError(path)

    mock_client = ZhiqiaoOpenClient(
        api_key=API_KEY,
        transport=httpx.MockTransport(handler),
        poll=PollConfig(interval_seconds=0, timeout_seconds=2),
    )
    monkeypatch.setattr(server, "_client", mock_client)
    try:
        res = await server.ask_zhiqiao_agent(query="看看它的估值")
        assert "需要进一步澄清，尚未生成完整报告" in res["status_summary"]
        assert "AI 投研分析报告已生成" not in res["status_summary"]
        with pytest.raises(GatewayError, match="需进一步澄清"):
            await server.ask_zhiqiao_agent(
                query="看看它的估值",
                export_format="markdown",
                output_path=str(tmp_path / "clarify.md"),
            )
    finally:
        await mock_client.aclose()
        monkeypatch.setattr(server, "_client", None)
