from __future__ import annotations

import json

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


def test_env_precedence_and_backward_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ZHIQIAO_API_KEY", raising=False)
    monkeypatch.delenv("ZHIQIAO_OPEN_API_KEY", raising=False)
    monkeypatch.delenv("ZHIQIAO_BASE_URL", raising=False)
    monkeypatch.delenv("ZHIQIAO_OPEN_BASE_URL", raising=False)

    with pytest.raises(ValueError, match="ZHIQIAO_API_KEY"):
        ZhiqiaoOpenClient()

    # 仅设置旧环境变量时向下兼容
    monkeypatch.setenv("ZHIQIAO_OPEN_API_KEY", LEGACY_API_KEY)
    monkeypatch.setenv("ZHIQIAO_OPEN_BASE_URL", "https://fallback.example.test/")
    c1 = ZhiqiaoOpenClient()
    assert c1.base_url == "https://fallback.example.test"

    # 同时设置新旧环境变量时新变量优先
    monkeypatch.setenv("ZHIQIAO_API_KEY", API_KEY)
    monkeypatch.setenv("ZHIQIAO_BASE_URL", "https://primary.example.test/")
    c2 = ZhiqiaoOpenClient()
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
async def test_mcp_tools_end_to_end_mocked(monkeypatch: pytest.MonkeyPatch) -> None:
    from zhiqiao_open_mcp import server

    calls: list[tuple[str, str, dict | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body, request.headers.get("Idempotency-Key")))
        path = request.url.path
        if path == "/zhiqiaoAgent/api/data/extract":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "message": "ok",
                    "data": {
                        "task_id": "ext_20261208_abc123",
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
            return httpx.Response(200, json={"statusCode": 200, "data": {"categories": [{"category": "行情", "count": 42}]}})
        if path == "/quant/listStrategiesBySession/":
            return httpx.Response(200, json={"statusCode": 200, "data": [{"id501": "s1", "name": "策略A"}]})
        if path == "/quant/data/query/":
            return httpx.Response(
                200,
                json={"statusCode": 200, "data": {"columns": ["id", "name", "date", "code", "value"], "rows": [], "missing": [], "failed": []}},
            )
        if path == "/zhiqiaoAgent/api/task/create":
            return httpx.Response(200, json={"task_id": "tsk_9", "status": "pending", "query": "分析茅台"})
        if path == "/zhiqiaoAgent/api/task/tsk_9/status":
            return httpx.Response(200, json={"task_id": "tsk_9", "status": "completed", "final_result": "报告正文"})
        raise AssertionError(f"unexpected path: {path}")

    async with make_client(handler) as client:
        monkeypatch.setattr(server, "gateway", lambda: client)

        # 收费工具未确认不得出站
        with pytest.raises(ConfirmationRequiredError):
            await server.extract_data(query="贵州茅台最新收盘价", require_confirm=False)
        with pytest.raises(ConfirmationRequiredError):
            await server.query_data(ids=["id_1"], start="2026-12-01", end="2026-12-08", require_confirm=False)
        with pytest.raises(ConfirmationRequiredError):
            await server.generate_analysis_report(query="分析茅台", require_confirm=False)
        assert calls == []

        # 1. extract_data（显式透传 idempotency_key）
        ext = await server.extract_data(
            query="贵州茅台最新收盘价", max_rows=5, idempotency_key="idem-ext-1", require_confirm=True
        )
        assert ext["task_id"] == "ext_20261208_abc123"
        assert calls[-1] == ("POST", "/zhiqiaoAgent/api/data/extract", {"query": "贵州茅台最新收盘价", "max_rows": 5}, "idem-ext-1")

        # 1b. extract_data（不传 idempotency_key 时自动生成非空 Idempotency-Key）
        await server.extract_data(query="贵州茅台最新收盘价", require_confirm=True)
        assert calls[-1][3] and len(calls[-1][3]) >= 16

        # 2. get_extract_detail
        detail = await server.get_extract_detail(task_id="ext_20261208_abc123", item_key="g0_r0")
        assert detail["total_rows"] == 1

        # 3. list_data_catalog
        cat = await server.list_data_catalog()
        assert cat["categories"][0]["count"] == 42

        # 4. list_strategies
        strats = await server.list_strategies()
        assert strats["result"][0]["id501"] == "s1"

        # 5. query_data
        qd = await server.query_data(ids=["id_1"], start="2026-12-01", end="2026-12-08", codes=["600519"], require_confirm=True)
        assert qd["columns"] == ["id", "name", "date", "code", "value"]

        # 6. generate_analysis_report
        rpt = await server.generate_analysis_report(query="分析茅台", speed_mode="fast", require_confirm=True)
        assert rpt["task_id"] == "tsk_9"
        assert rpt["status"] == "completed"
        assert rpt["final_result"] == "报告正文"
