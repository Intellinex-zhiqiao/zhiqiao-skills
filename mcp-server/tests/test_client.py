from __future__ import annotations

import json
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
    expand_report_cards,
    validate_export_path,
    validate_report_id,
)

# 测试用占位 Key（sk-test- 前缀，符合 scan_secrets 白名单）。
API_KEY = "sk-test-" + "key_value_001"
LEGACY_API_KEY = "sk-zhiqiao-" + "test_key_value"
TASK_STATUS_PATH = "/zhiqiaoAgent/api/task/{task_id}/status"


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

        # 收费工具未确认不得出站，且提示可先查余额/联网搜索扣费
        with pytest.raises(ConfirmationRequiredError, match="get_quota_balance"):
            await server.extract_data(query="贵州茅台最新收盘价", require_confirm=False)
        with pytest.raises(ConfirmationRequiredError, match="get_quota_balance"):
            await server.query_data(ids=["30c51cfd8cc2fe09"], start="2026-12-01", end="2026-12-08", require_confirm=False)
        with pytest.raises(ConfirmationRequiredError, match="联网搜索"):
            await server.generate_analysis_report(query="分析茅台", enable_search=True, require_confirm=False)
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

        # 7. generate_analysis_report（自动展开 [[CARD:1]] + 一步落盘且不把 export 参数发给 /task/create）
        rpt = await server.generate_analysis_report(
            query="分析茅台",
            speed_mode="fast",
            require_confirm=True,
            export_format="pdf",
            output_path="out/mt.pdf",
        )
        assert rpt["task_id"] == "tsk_9"
        assert rpt["report_id"] == "rpt_9"
        assert "[[CARD:" not in rpt["final_result"]
        assert "| 年度 | 营收 |" in rpt["final_result"]
        assert rpt["billing_summary"] == {"total_quota": 10, "search_quota": 2, "search_calls": 1, "balance_after": 240}
        assert (tmp_path / "out/mt.pdf").read_bytes().startswith(b"%PDF-")
        create_call = [c for c in calls if c[1] == "/zhiqiaoAgent/api/task/create"][-1]
        assert create_call[2] == {"query": "分析茅台", "speed_mode": "fast", "enable_search": True}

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
        rpt = await server.generate_analysis_report(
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

        # 0. run_factor_icir 默认未确认不发请求且提示 5 算力/失败取消扣 0
        with pytest.raises(ConfirmationRequiredError, match="5 算力"):
            await server.run_factor_icir(
                factor_id6="93ef8d17f897e561",
                start_date="2025-01-01",
                end_date="2025-06-30",
                require_confirm=False,
            )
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
async def test_all_12_mcp_tools_attach_isolated_attribution_and_skip_on_non_success(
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
        if path == "/zhiqiaoAgent/api/task/create":
            return httpx.Response(202, json={"task_id": "tsk_attr_1", "status": "pending"})
        if path == "/zhiqiaoAgent/api/task/tsk_attr_1/status":
            return httpx.Response(
                200,
                json={"task_id": "tsk_attr_1", "status": "completed", "report_id": "rpt_attr_1", "final_result": "# 报告正文"},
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
            "generate_analysis_report": await server.generate_analysis_report(
                query="分析白酒",
                export_format="pdf",
                output_path="rep_inline.pdf",
                require_confirm=True,
            ),
            "export_report": await server.export_report(report_id="rpt_attr_1", format="pdf", output_path="rep_standalone.pdf"),
            "run_factor_icir": await server.run_factor_icir(
                factor_id6="93ef8d17f897e561",
                start_date="2025-01-01",
                end_date="2025-06-30",
                require_confirm=True,
            ),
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
    assert "attribution" not in results["generate_analysis_report"]["export"]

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
