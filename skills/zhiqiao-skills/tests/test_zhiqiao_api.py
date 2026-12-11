from __future__ import annotations

import email.message
import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "skills/zhiqiao-skills/scripts/zhiqiao_api.py"
SCAN_PATH = REPO_ROOT / "scripts/scan_secrets.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


cli = _load_module("zhiqiao_api_under_test", SCRIPT_PATH)
scan_secrets = _load_module("scan_secrets_under_test", SCAN_PATH)

TEST_KEY = "sk-test-" + "unit_key_0001"


class FakeResponse:
    def __init__(
        self,
        payload: Any = None,
        status: int = 200,
        *,
        raw_bytes: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        if raw_bytes is not None:
            self._raw = raw_bytes
        else:
            self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_: object) -> None:
        return None


def _make_http_error(
    status: int,
    payload: Any,
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return urllib.error.HTTPError(
        url="https://api.zhiqiaocaijing.com/test",
        code=status,
        msg="err",
        hdrs=msg,
        fp=io.BytesIO(raw),
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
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


def test_list_catalog_and_list_strategies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    seen: list[tuple[str, str, dict[str, str], Any]] = []

    def fake_opener(req, timeout=None):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        seen.append((req.get_method(), req.full_url, dict(req.header_items()), body))
        if req.full_url.endswith("/quant/data/catalog/"):
            return FakeResponse({"statusCode": 200, "data": {"categories": ["行情", "财务"]}})
        return FakeResponse({"statusCode": 200, "data": {"strategies": [{"id": "s1"}]}})

    code, out = cli.run_cli(["list-catalog"], opener=fake_opener)
    assert code == 0
    assert out["ok"] is True
    assert out["data"] == {"categories": ["行情", "财务"]}
    assert seen[0][0] == "GET"
    assert seen[0][1] == "https://api.zhiqiaocaijing.com/quant/data/catalog/"
    assert seen[0][2]["X-api-key"] == TEST_KEY

    code2, out2 = cli.run_cli(["list-strategies"], opener=fake_opener)
    assert code2 == 0
    assert out2["data"] == {"strategies": [{"id": "s1"}]}
    assert seen[1][0] == "POST"
    assert seen[1][1] == "https://api.zhiqiaocaijing.com/quant/listStrategiesBySession/"
    assert seen[1][3] == {}


def test_get_extract_detail_and_bearer_fallback_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_OPEN_API_KEY", TEST_KEY)
    monkeypatch.setenv("ZHIQIAO_AUTH_SCHEME", "bearer")
    captured: list[Any] = []

    def fake_opener(req, timeout=None):
        captured.append(req)
        return FakeResponse({"rows": [{"code": "600519.SH"}], "page": 2})

    code, out = cli.run_cli(
        [
            "get-extract-detail",
            "--task-id",
            "t_123",
            "--round",
            "2",
            "--task-index",
            "1",
            "--item-key",
            "table_0",
            "--page",
            "2",
            "--page-size",
            "20",
            "--include-preset",
        ],
        opener=fake_opener,
    )
    assert code == 0
    assert out["data"]["page"] == 2
    req = captured[0]
    assert req.get_method() == "GET"
    assert "/zhiqiaoAgent/api/task/t_123/extract_detail?" in req.full_url
    assert "page=2" in req.full_url
    assert "include_preset=true" in req.full_url
    assert req.get_header("Authorization") == f"Bearer {TEST_KEY}"


@pytest.mark.parametrize(
    "argv, expected_op, expected_path",
    [
        (["query-data", "--ids", "30c51cfd8cc2fe09,3c37a33fc7959e45", "--start", "2025-01-01", "--end", "2025-01-10"], "query-data", "/quant/data/query/"),
        (["extract-data", "--query", "茅台收盘价"], "extract-data", "/zhiqiaoAgent/api/data/extract"),
        (["generate-report", "--query", "分析白酒行业"], "generate-report", "/zhiqiaoAgent/api/task/create"),
    ],
)
def test_billable_commands_refuse_without_confirm(argv: list[str], expected_op: str, expected_path: str) -> None:
    called = False

    def fail_opener(req, timeout=None):
        nonlocal called
        called = True
        raise AssertionError("HTTP should not be called without --confirm")

    code, out = cli.run_cli(argv, opener=fail_opener)
    assert code == 2
    assert called is False
    assert out["ok"] is False
    assert out["confirmation_required"] is True
    assert out["operation"] == expected_op
    assert out["path"] == expected_path
    assert "--confirm" in out["hint"]
    assert "balance" in out["hint"]
    if expected_op == "generate-report":
        assert "联网搜索" in out["billing_notice"]


def test_query_data_and_extract_data_with_confirm_and_idempotency(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    calls: list[tuple[Any, float]] = []

    def fake_opener(req, timeout=None):
        calls.append((req, timeout))
        if "/quant/data/query/" in req.full_url:
            return FakeResponse({
                "statusCode": 200,
                "data": {
                    "columns": ["id", "name", "date", "code", "value"],
                    "rows": [["30c51cfd8cc2fe09", "收盘价(不复权)", "2025-01-02", "600519", 1500.0]],
                    "missing": [],
                    "failed": [],
                    "quota_cost": 2,
                },
            })
        return FakeResponse({
            "code": 0,
            "message": "ok",
            "data": {
                "task_id": "ext_001",
                "extract_id": "ext_001",
                "truncated": False,
                "groups": [{"group_idx": 0, "columns": ["code", "close"], "results": [{"code": "600519", "close": 1500.0}]}],
                "meta": {"quota_charged": 1},
            },
        })

    code, out = cli.run_cli(
        [
            "query-data",
            "--ids",
            "30c51cfd8cc2fe09,3c37a33fc7959e45",
            "--start",
            "2025-01-02",
            "--end",
            "2025-01-10",
            "--codes",
            "600519.SH,000858.SZ",
            "--confirm",
        ],
        opener=fake_opener,
    )
    assert code == 0
    assert out["ok"] is True
    assert "完整完成" in out["status_summary"]
    assert out["billing_summary"]["total_quota"] == 2
    req0, _ = calls[0]
    assert req0.get_header("Idempotency-key")
    body0 = json.loads(req0.data.decode("utf-8"))
    assert body0 == {
        "ids": ["30c51cfd8cc2fe09", "3c37a33fc7959e45"],
        "start": "2025-01-02",
        "end": "2025-01-10",
        "codes": ["600519.SH", "000858.SZ"],
    }

    code2, out2 = cli.run_cli(
        [
            "extract-data",
            "--query",
            "贵州茅台近5日收盘价",
            "--as-of-date",
            "2025-01-10",
            "--max-rows",
            "50",
            "--page-size",
            "10",
            "--idempotency-key",
            "fixed-key-001",
            "--confirm",
        ],
        opener=fake_opener,
    )
    assert code2 == 0
    assert out2["ok"] is True
    assert "完整完成" in out2["status_summary"]
    assert "ext_001" in out2["status_summary"]
    assert out2["billing_summary"]["total_quota"] == 1
    req1, timeout1 = calls[1]
    assert timeout1 >= 70.0
    assert req1.get_header("Idempotency-key") == "fixed-key-001"
    body1 = json.loads(req1.data.decode("utf-8"))
    assert body1 == {
        "query": "贵州茅台近5日收盘价",
        "as_of_date": "2025-01-10",
        "max_rows": 50,
        "page_size": 10,
    }


def test_cli_rejects_api_key_flag(capsys: pytest.CaptureFixture[str]) -> None:
    leaked = "sk-test-" + "cli_secret_8888"
    with pytest.raises(SystemExit) as exc_info:
        cli.run_cli(["list-catalog", "--api-key", leaked])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert leaked not in err
    assert "[REDACTED]" in err

    with pytest.raises(SystemExit) as exc_info2:
        cli.run_cli(["list-catalog", f"--api-key={leaked}"])
    assert exc_info2.value.code == 2
    err2 = capsys.readouterr().err
    assert leaked not in err2
    assert "[REDACTED]" in err2


def test_default_opener_blocks_redirect_without_forwarding_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    import http.server
    import threading

    stolen_hits: list[dict[str, str]] = []

    class TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            stolen_hits.append(dict(self.headers.items()))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_: object) -> None:
            return None

    target_srv = http.server.HTTPServer(("127.0.0.1", 0), TargetHandler)
    target_port = target_srv.server_address[1]

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/stolen")
            self.end_headers()

        def log_message(self, *_: object) -> None:
            return None

    redir_srv = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
    redir_port = redir_srv.server_address[1]

    t1 = threading.Thread(target=target_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=redir_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
        monkeypatch.setenv("ZHIQIAO_BASE_URL", f"http://127.0.0.1:{redir_port}")
        code, out = cli.run_cli(["list-catalog"])
        assert code == 1
        assert out["category"] == "redirect_blocked"
        assert out["status_code"] == 307
        assert stolen_hits == []
    finally:
        redir_srv.shutdown()
        target_srv.shutdown()
        redir_srv.server_close()
        target_srv.server_close()


def test_key_redaction_in_error_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_like = "sk-test-" + "never_leak_9999"
    monkeypatch.setenv("ZHIQIAO_API_KEY", secret_like)

    def fake_opener(req, timeout=None):
        raise _make_http_error(401, {"detail": {"code": "invalid", "message": f"bad key {secret_like}"}})

    code, out = cli.run_cli(["list-catalog"], opener=fake_opener)
    assert code == 1
    assert out["category"] == "invalid"
    serialized = json.dumps(out, ensure_ascii=False)
    assert secret_like not in serialized
    assert "[REDACTED]" in serialized


@pytest.mark.parametrize(
    "url, allowed",
    [
        ("https://api.zhiqiaocaijing.com", True),
        ("http://localhost:8080", True),
        ("http://127.0.0.1:9000", True),
        ("http://api.zhiqiaocaijing.com", False),
        ("http://192." + "168.1.2:8000", False),
        ("ftp://api.zhiqiaocaijing.com", False),
    ],
)
def test_https_base_url_validation(monkeypatch: pytest.MonkeyPatch, url: str, allowed: bool) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    monkeypatch.setenv("ZHIQIAO_BASE_URL", url)

    def fake_opener(req, timeout=None):
        return FakeResponse({"data": {"ok": True}})

    code, out = cli.run_cli(["list-catalog"], opener=fake_opener)
    if allowed:
        assert code == 0
    else:
        assert code == 1
        assert out["category"] == "config_error"
        assert out["code"] == "INVALID_BASE_URL"


@pytest.mark.parametrize(
    "status, payload, headers, expected_category, expected_retry",
    [
        (401, {"detail": {"code": "invalid", "message": "invalid key"}}, {}, "invalid", None),
        (402, {"detail": {"code": "quota_insufficient", "message": "余额不足", "quota_code": 4001}}, {}, "quota_insufficient", None),
        (403, {"detail": {"code": "scope_denied", "message": "权限不足"}}, {}, "scope_denied", None),
        (403, {"data": {"error": "ip_denied", "message": "IP denied"}}, {}, "ip_denied", None),
        (403, {"detail": {"code": "api_key_route_not_allowed", "message": "无权访问该路由"}}, {}, "route_not_allowed", None),
        (403, {"detail": {"code": "forbidden", "message": "not owner"}}, {}, "forbidden", None),
        (422, {"detail": [{"loc": ["body", "query"], "msg": "field required"}]}, {}, "validation_error", None),
        (429, {"error": {"code": "rate_limited", "message": "too many"}}, {"Retry-After": "12"}, "rate_limited", 12),
        (503, {"detail": {"code": "upstream_unavailable", "message": "down"}}, {}, "upstream_unavailable", None),
        (500, {"message": "internal error"}, {}, "server_error", None),
    ],
)
def test_error_classification(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    payload: dict[str, Any],
    headers: dict[str, str],
    expected_category: str,
    expected_retry: int | None,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    def fake_opener(req, timeout=None):
        raise _make_http_error(status, payload, headers)

    code, out = cli.run_cli(["list-catalog"], opener=fake_opener)
    assert code == 1
    assert out["category"] == expected_category
    assert out["status_code"] == status
    if expected_retry is not None:
        assert out["retry_after"] == expected_retry


def test_request_timeout_classification(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    def fake_opener(req, timeout=None):
        raise TimeoutError("timed out")

    code, out = cli.run_cli(["list-catalog"], opener=fake_opener)
    assert code == 1
    assert out["category"] == "timeout"


def test_generate_report_poll_success_and_no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    calls: list[tuple[str, str]] = []
    status_responses = [
        FakeResponse({"task_id": "rep_001", "status": "executing"}),
        FakeResponse({
            "task_id": "rep_001",
            "status": "completed",
            "final_result": "# 投研报告",
            "quota_consumed": {"amount": 8, "search_quota": 0, "search_calls": 0, "remaining": 92},
        }),
    ]

    def fake_opener(req, timeout=None):
        calls.append((req.get_method(), req.full_url))
        if req.full_url.endswith("/zhiqiaoAgent/api/task/create"):
            return FakeResponse({"task_id": "rep_001", "status": "pending"})
        if "/zhiqiaoAgent/api/task/rep_001/status" in req.full_url:
            return status_responses.pop(0)
        if "/zhiqiaoAgent/api/reports" in req.full_url:
            return FakeResponse([])
        raise AssertionError(f"unexpected url: {req.full_url}")

    clock = [0.0]

    def fake_sleep(sec: float) -> None:
        clock[0] += sec

    code, out = cli.run_cli(
        [
            "generate-report",
            "--query",
            "分析白酒板块",
            "--speed-mode",
            "fast",
            "--no-search",
            "--poll-interval",
            "0.5",
            "--timeout",
            "10",
            "--confirm",
        ],
        opener=fake_opener,
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: clock[0],
    )
    assert code == 0
    assert out["ok"] is True
    assert out["task_id"] == "rep_001"
    assert out["status"] == "completed"
    assert out["data"]["final_result"] == "# 投研报告"
    assert "完整完成" in out["status_summary"]
    assert out["billing_summary"] == {
        "total_quota": 8,
        "search_quota": 0,
        "search_calls": 0,
        "balance_after": 92,
    }
    assert [m for m, _ in calls[:3]] == ["POST", "GET", "GET"]

    # --no-wait 仅创建不轮询
    no_wait_calls: list[str] = []

    def fake_opener_nowait(req, timeout=None):
        no_wait_calls.append(req.get_method())
        return FakeResponse({"task_id": "rep_002", "status": "pending"})

    code2, out2 = cli.run_cli(
        ["generate-report", "--query", "测试", "--no-wait", "--confirm"],
        opener=fake_opener_nowait,
    )
    assert code2 == 0
    assert out2["task_id"] == "rep_002"
    assert no_wait_calls == ["POST"]


def test_generate_report_terminal_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    responses = [
        FakeResponse({"task_id": "rep_fail", "status": "pending"}),
        FakeResponse({"task_id": "rep_fail", "status": "failed", "error_message": "上游分析失败"}),
    ]

    def fake_opener(req, timeout=None):
        return responses.pop(0)

    code, out = cli.run_cli(
        ["generate-report", "--query", "测试失败", "--confirm"],
        opener=fake_opener,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: 0.0,
    )
    assert code == 1
    assert out["ok"] is False
    assert out["category"] == "job_failed"
    assert out["status"] == "failed"
    assert out["task_id"] == "rep_fail"


def test_generate_report_poll_timeout_never_resubmits_create(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    post_count = 0
    get_count = 0

    def fake_opener(req, timeout=None):
        nonlocal post_count, get_count
        if req.get_method() == "POST":
            post_count += 1
            return FakeResponse({"task_id": "rep_timeout_1", "status": "pending"})
        get_count += 1
        return FakeResponse({"task_id": "rep_timeout_1", "status": "executing"})

    clock = [0.0]

    def fake_sleep(sec: float) -> None:
        clock[0] += sec

    code, out = cli.run_cli(
        [
            "generate-report",
            "--query",
            "长耗时报告",
            "--poll-interval",
            "1.0",
            "--timeout",
            "2.5",
            "--confirm",
        ],
        opener=fake_opener,
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: clock[0],
    )
    assert code == 1
    assert out["ok"] is False
    assert out["status"] == "timeout"
    assert out["task_id"] == "rep_timeout_1"
    assert out["poll_path"] == "/zhiqiaoAgent/api/task/rep_timeout_1/status"
    assert "严禁自动重发" in out["message"]
    assert post_count == 1
    assert get_count >= 1


def test_generate_report_poll_error_preserves_task_id_and_poll_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    post_count = 0

    def fake_opener(req, timeout=None):
        nonlocal post_count
        if req.get_method() == "POST":
            post_count += 1
            return FakeResponse({"task_id": "rep_mid_503", "status": "pending"})
        raise _make_http_error(503, {"detail": {"code": "upstream_unavailable", "message": "temporary down"}})

    code, out = cli.run_cli(
        ["generate-report", "--query", "轮询中途 503", "--confirm"],
        opener=fake_opener,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: 0.0,
    )
    assert code == 1
    assert out["ok"] is False
    assert out["category"] == "upstream_unavailable"
    assert out["task_id"] == "rep_mid_503"
    assert out["poll_path"] == "/zhiqiaoAgent/api/task/rep_mid_503/status"
    assert "严禁自动重发" in out["hint"]
    assert post_count == 1


def test_billable_create_error_echoes_idempotency_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    sent_keys: list[str] = []

    def fake_opener(req, timeout=None):
        sent_keys.append(req.get_header("Idempotency-key"))
        raise TimeoutError("create timed out")

    code, out = cli.run_cli(["extract-data", "--query", "超时重试测试", "--confirm"], opener=fake_opener)
    assert code == 1
    assert out["category"] == "timeout"
    assert len(sent_keys) == 1 and sent_keys[0]
    assert out["idempotency_key"] == sent_keys[0]
    assert sent_keys[0] in out["hint"]


def test_windows_utf8_stdio_and_chinese_json_output(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    reconfigured: list[tuple[str | None, str | None]] = []

    class DummyStream:
        def reconfigure(self, *, encoding: str | None = None, errors: str | None = None) -> None:
            reconfigured.append((encoding, errors))

    monkeypatch.setattr(cli.sys, "stdout", DummyStream())
    monkeypatch.setattr(cli.sys, "stderr", DummyStream())
    cli.configure_utf8_stdio()
    assert reconfigured == [("utf-8", "replace"), ("utf-8", "replace")]

    # 验证 main() 输出 ensure_ascii=False 的中文 JSON
    monkeypatch.undo()
    exit_code = cli.main(["extract-data", "--query", "贵州茅台收盘价"])
    assert exit_code == 2
    captured = capsys.readouterr().out
    assert "贵州茅台收盘价" in captured
    parsed = json.loads(captured)
    assert parsed["confirmation_required"] is True


def test_scan_secrets_allows_public_security_email_and_blocks_internal_domain() -> None:
    assert scan_secrets.scan_text("官方安全联络邮箱：jakelin@zhiqiaoai.com", "SECURITY.md") == []
    internal_hits = scan_secrets.scan_text("https://" + "gitlab" + ".zhiqiaoai.com/group/repo", "doc.md")
    assert any("internal domain" in hit for hit in internal_hits)
    assert scan_secrets.scan() == []


def test_balance_command_free_and_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    seen: list[str] = []

    def fake_opener(req, timeout=None):
        seen.append(f"{req.get_method()} {req.full_url}")
        return FakeResponse({
            "code": 0,
            "data": {
                "remaining_quota": 320,
                "monthly_limit": 500,
                "monthly_used": 180,
                "plan_name": "专业版",
                "vip_level": 2,
                "api_key_quota_limit": 5,
                "api_key_quota_used": 2,
                "as_of": 1765353600,
            },
        })

    code, out = cli.run_cli(["balance"], opener=fake_opener)
    assert code == 0
    assert out["ok"] is True
    assert list(out.keys())[0] == "status_summary"
    assert "320" in out["status_summary"]
    assert "180/500" in out["status_summary"]
    assert out["data"]["plan_name"] == "专业版"
    assert seen == ["GET https://api.zhiqiaocaijing.com/vip/open/balance"]


def test_list_catalog_filter_params_and_examples(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    urls: list[str] = []

    def fake_opener(req, timeout=None):
        urls.append(req.full_url)
        return FakeResponse({
            "statusCode": 200,
            "data": {
                "items": [
                    {"id6": "30c51cfd8cc2fe09", "name": "收盘价(不复权)", "stype": "microscopic"},
                ]
            },
        })

    code, out = cli.run_cli(
        ["list-catalog", "--keyword", "收盘价", "--category", "行情技术", "--stype", "microscopic", "--limit", "5"],
        opener=fake_opener,
    )
    assert code == 0
    assert "30c51cfd8cc2fe09" in out["status_summary"]
    assert "30c51cfd8cc2fe09" in out["query_example"]
    assert "600519.SH" in out["code_format_hint"]
    assert "keyword=" in urls[0] and "category=" in urls[0] and "stype=microscopic" in urls[0] and "limit=5" in urls[0]


def test_query_data_invalid_id_close_zero_rows_and_partial_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    def fake_opener_invalid(req, timeout=None):
        return FakeResponse({
            "statusCode": 200,
            "data": {
                "columns": ["id", "name", "date", "code", "value"],
                "rows": [],
                "missing": [],
                "failed": [{"id": "close", "name": "", "reason": "库内无此数据ID", "pending": False}],
                "quota_cost": 0,
            },
        })

    code, out = cli.run_cli(
        ["query-data", "--ids", "close", "--start", "2025-01-02", "--end", "2025-01-05", "--codes", "600519.SH", "--confirm"],
        opener=fake_opener_invalid,
    )
    assert code == 0
    assert "没有找到指标 close" in out["status_summary"]
    assert "0 行" in out["status_summary"]
    assert "0 算力" in out["status_summary"]
    assert "list-catalog --keyword 收盘价" in out["status_summary"]
    assert out["billing_summary"]["total_quota"] == 0

    def fake_opener_zero_charged(req, timeout=None):
        return FakeResponse({
            "statusCode": 200,
            "data": {
                "columns": ["id", "name", "date", "code", "value"],
                "rows": [],
                "missing": [{"id": "30c51cfd8cc2fe09", "name": "收盘价(不复权)", "ranges": ["2025-01-01"]}],
                "failed": [],
                "quota_cost": 2,
            },
        })

    code2, out2 = cli.run_cli(
        ["query-data", "--ids", "30c51cfd8cc2fe09", "--start", "2025-01-01", "--end", "2025-01-01", "--codes", "600519.SH", "--confirm"],
        opener=fake_opener_zero_charged,
    )
    assert code2 == 0
    assert "实扣 2 算力" in out2["status_summary"]


def test_generate_report_auto_hydrates_cards_and_one_step_export(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    monkeypatch.chdir(tmp_path)
    create_bodies: list[dict[str, Any]] = []

    def fake_opener(req, timeout=None):
        if req.full_url.endswith("/zhiqiaoAgent/api/task/create"):
            create_bodies.append(json.loads(req.data.decode("utf-8")))
            return FakeResponse({"task_id": "tsk_exp_1", "status": "pending"})
        if "/zhiqiaoAgent/api/task/tsk_exp_1/status" in req.full_url:
            return FakeResponse({
                "task_id": "tsk_exp_1",
                "status": "completed",
                "final_result": "# 简版正文",
                "quota_consumed": {"amount": 12, "search_quota": 3, "search_calls": 2, "remaining": 88},
            })
        if "/zhiqiaoAgent/api/reports?limit=20" in req.full_url:
            return FakeResponse([{"report_id": "rpt_888", "task_id": "tsk_exp_1"}])
        if req.full_url.endswith("/zhiqiaoAgent/api/reports/rpt_888"):
            return FakeResponse({
                "report_id": "rpt_888",
                "final_result": "# 完整研报\n\n[[CARD:1]]\n\n[[CARD:2]]\n\n[[CARD:99]]",
                "cards": [
                    {"id": 1, "type": "table", "title": "核心估值", "columns": ["股票", "PE"], "rows": [["茅台", "22.5"]]},
                    {"id": 2, "type": "kpi", "title": "关键指标", "items": [{"label": "ROE", "value": "31%", "delta": "+1.2%"}]},
                ],
            })
        if req.full_url.endswith("/zhiqiaoAgent/api/reports/rpt_888/pdf"):
            return FakeResponse(raw_bytes=b"%PDF-1.7\n%mock pdf content\n")
        raise AssertionError(f"unexpected url: {req.full_url}")

    code, out = cli.run_cli(
        [
            "generate-report",
            "--query",
            "分析茅台",
            "--export-format",
            "pdf",
            "--output-path",
            "out/report.pdf",
            "--confirm",
        ],
        opener=fake_opener,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: 0.0,
    )
    assert code == 0
    assert create_bodies == [{"query": "分析茅台", "speed_mode": "normal", "enable_search": True}]
    assert out["report_id"] == "rpt_888"
    assert "[[CARD:" not in out["data"]["final_result"]
    assert "| 股票 | PE |" in out["data"]["final_result"]
    assert "| ROE | 31% | +1.2% |" in out["data"]["final_result"]
    assert len(out["data"]["cards"]) == 2
    assert out["billing_summary"] == {
        "total_quota": 12,
        "search_quota": 3,
        "search_calls": 2,
        "balance_after": 88,
    }
    assert "联网搜索 3 算力/2 次" in out["status_summary"]
    pdf_file = tmp_path / "out/report.pdf"
    assert pdf_file.exists() and pdf_file.read_bytes().startswith(b"%PDF-")


def test_export_report_pdf_docx_markdown_and_security_guards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    monkeypatch.chdir(tmp_path)

    def fake_opener(req, timeout=None):
        if req.full_url.endswith("/pdf"):
            return FakeResponse(raw_bytes=b"%PDF-1.4\nbody")
        if req.full_url.endswith("/docx"):
            return FakeResponse(raw_bytes=b"PK\x03\x04docx-bytes")
        if req.full_url.endswith("/rpt_md1"):
            return FakeResponse({
                "report_id": "rpt_md1",
                "final_result": "# 标题\n\n[[CARD:0]]",
                "cards": [{"type": "kv", "title": "概况", "items": [{"k": "评级", "v": "买入"}]}],
            })
        raise AssertionError(f"unexpected url: {req.full_url}")

    c_pdf, o_pdf = cli.run_cli(["export-report", "--report-id", "rpt_pdf1", "--format", "pdf", "--output", "a.pdf"], opener=fake_opener)
    assert c_pdf == 0 and o_pdf["bytes_written"] == len(b"%PDF-1.4\nbody")
    c_docx, o_docx = cli.run_cli(["export-report", "--report-id", "rpt_doc1", "--format", "docx", "--output", "b.docx"], opener=fake_opener)
    assert c_docx == 0 and (tmp_path / "b.docx").read_bytes().startswith(b"PK\x03\x04")
    c_md, o_md = cli.run_cli(["export-report", "--report-id", "rpt_md1", "--format", "markdown", "--output", "c.md"], opener=fake_opener)
    assert c_md == 0 and "| 评级 | 买入 |" in (tmp_path / "c.md").read_text(encoding="utf-8")

    # 魔数错误拒绝落盘
    def bad_pdf_opener(req, timeout=None):
        return FakeResponse(raw_bytes=b"<html>not a pdf</html>")

    c_bad, o_bad = cli.run_cli(["export-report", "--report-id", "rpt_bad", "--format", "pdf", "--output", "bad.pdf"], opener=bad_pdf_opener)
    assert c_bad == 1 and o_bad["code"] == "INVALID_EXPORT_CONTENT"
    assert not (tmp_path / "bad.pdf").exists()

    # 路径穿越 / 驱动器相对路径 / 尾斜杠 / 已有目录 / 扩展名不匹配 / 非法 report_id 均拒绝且不发网络请求
    def never_opener(req, timeout=None):
        raise AssertionError("should not make network call")

    (tmp_path / "dir.pdf").mkdir()
    for bad_out in ("../escape.pdf", "C:" + "escape.pdf", "out.pdf/", "dir.pdf", "bad\n.pdf"):
        c_tr, o_tr = cli.run_cli(["export-report", "--report-id", "rpt_1", "--format", "pdf", "--output", bad_out], opener=never_opener)
        assert c_tr == 1 and o_tr["category"] == "validation_error", (bad_out, o_tr)

    c_ext, o_ext = cli.run_cli(["export-report", "--report-id", "rpt_1", "--format", "pdf", "--output", "wrong.txt"], opener=never_opener)
    assert c_ext == 1 and o_ext["code"] == "INVALID_OUTPUT_EXTENSION"

    for bad_rid in ("../evil", "rpt_1\r\n", "rpt%2f1", "%2e%2e", "a/b", "a\\b"):
        c_rid, o_rid = cli.run_cli(["export-report", "--report-id", bad_rid, "--format", "pdf", "--output", "ok.pdf"], opener=never_opener)
        assert c_rid == 1 and o_rid["code"] == "INVALID_REPORT_ID", (bad_rid, o_rid)

    # 3xx 重定向拦截（防 API Key 外泄）
    def redir_opener(req, timeout=None):
        raise _make_http_error(307, {"detail": "redirect"})

    c_rd, o_rd = cli.run_cli(["export-report", "--report-id", "rpt_1", "--format", "pdf", "--output", "redir.pdf"], opener=redir_opener)
    assert c_rd == 1 and o_rd["category"] == "redirect_blocked"
    assert not (tmp_path / "redir.pdf").exists()

    # 符号链接逃逸拒绝（通过模拟 is_symlink 兼容无管理员权限的 Windows 环境）
    orig_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self.name == "sym_dir":
            return True
        return orig_is_symlink(self)

    (tmp_path / "sym_dir").mkdir()
    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    c_sym, o_sym = cli.run_cli(["export-report", "--report-id", "rpt_1", "--format", "pdf", "--output", "sym_dir/out.pdf"], opener=never_opener)
    assert c_sym == 1 and o_sym["code"] == "SYMLINK_PATH_BLOCKED"


def test_generate_report_partial_status_and_crlf_card_expansion(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    monkeypatch.chdir(tmp_path)

    def fake_opener(req, timeout=None):
        if req.full_url.endswith("/zhiqiaoAgent/api/task/create"):
            return FakeResponse({"task_id": "tsk_p2", "status": "pending"})
        if "/zhiqiaoAgent/api/task/tsk_p2/status" in req.full_url:
            return FakeResponse({"task_id": "tsk_p2", "status": "partial", "report_id": "rpt_p2", "final_result": ""})
        if req.full_url.endswith("/zhiqiaoAgent/api/reports/rpt_p2"):
            return FakeResponse({
                "report_id": "rpt_p2",
                "content": "# 局部研报\r\n\r\n[[CARD:1]]",
                "cards": [{"id": 1, "type": "table", "title": "摘要表", "columns": ["指标", "值"], "rows": [["PE", "15"]]}],
            })
        raise AssertionError(f"unexpected url: {req.full_url}")

    code, out = cli.run_cli(
        ["generate-report", "--query", "测试 partial", "--export-format", "markdown", "--output-path", "p2.md", "--confirm"],
        opener=fake_opener,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: 0.0,
    )
    assert code == 0
    assert "部分完成" in out["status_summary"]
    assert "| PE | 15 |" in out["data"]["final_result"]
    assert "| PE | 15 |" in (tmp_path / "p2.md").read_text(encoding="utf-8")
