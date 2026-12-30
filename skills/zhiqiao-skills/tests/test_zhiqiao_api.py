from __future__ import annotations

import email.message
import importlib.util
import io
import json
import re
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
    monkeypatch.setenv("ZHIQIAO_DISABLE_UPDATE_CHECK", "1")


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
        (["query-data", "--ids", "30c51cfd8cc2fe09,3c37a33fc7959e45", "--start", "2025-01-01", "--end", "2025-01-10", "--dry-run"], "query-data", "/quant/data/query/"),
        (["extract-data", "--query", "茅台收盘价", "--dry-run"], "extract-data", "/zhiqiaoAgent/api/data/extract"),
        (["ask", "--query", "分析白酒行业", "--dry-run"], "ask", "/zhiqiaoAgent/api/task/create"),
        (["generate-report", "--query", "分析白酒行业", "--dry-run"], "generate-report", "/zhiqiaoAgent/api/task/create"),
    ],
)
def test_billable_commands_dry_run_skips_http(argv: list[str], expected_op: str, expected_path: str) -> None:
    called = False

    def fail_opener(req, timeout=None):
        nonlocal called
        called = True
        raise AssertionError("HTTP should not be called with --dry-run")

    code, out = cli.run_cli(argv, opener=fail_opener)
    assert code == 0
    assert called is False
    assert out["ok"] is True
    assert out["dry_run"] is True
    assert out["charged"] is False
    assert out["operation"] == expected_op
    assert out["path"] == expected_path
    assert "--dry-run" in out["hint"]
    assert "balance" in out["hint"]
    if expected_op in ("ask", "generate-report"):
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
                    "rows": [
                        ["30c51cfd8cc2fe09", "收盘价(不复权)", "2025-01-02", "600519", 1500.0],
                        ["30c51cfd8cc2fe09", "收盘价(不复权)", "2025-01-02", "000858", 130.0],
                    ],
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

    # 验证 main() 输出 ensure_ascii=False 的中文 JSON（--dry-run 不发请求）
    monkeypatch.undo()
    exit_code = cli.main(["extract-data", "--query", "贵州茅台收盘价", "--dry-run"])
    assert exit_code == 0
    captured = capsys.readouterr().out
    assert "贵州茅台收盘价" in captured
    parsed = json.loads(captured)
    assert parsed["dry_run"] is True
    assert parsed["charged"] is False


def test_scan_secrets_allows_public_security_email_and_blocks_internal_domain() -> None:
    assert scan_secrets.scan_text("官方安全联络邮箱：jakelin@zhiqiaoai.com", "SECURITY.md") == []
    internal_hits = scan_secrets.scan_text("https://" + "git" + "lab" + ".zhiqiaoai.com/group/repo", "doc.md")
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
    assert len(create_bodies) == 1
    assert create_bodies[0]["query"] == "分析茅台"
    assert create_bodies[0]["speed_mode"] == "normal"
    assert create_bodies[0]["enable_search"] is True
    assert re.fullmatch(r"conv_[0-9a-f]{16}", create_bodies[0]["conversation_id"])
    assert out["conversation_id"] == create_bodies[0]["conversation_id"]
    assert "conversation_id" in out["conversation_tip"]
    assert out["execution_summary"]["exportable_report_id"] == "rpt_888"
    assert out["report_id"] == "rpt_888"
    assert "[[CARD:" not in out["data"]["final_result"]
    assert "| 股票 | PE |" in out["data"]["final_result"]
    assert "| ROE | 31% | +1.2% |" in out["data"]["final_result"]
    assert "cards" not in out["data"]
    assert out["data"]["card_count"] == 2
    assert out["data"]["cards_inlined"] is True
    assert out["data"]["expanded_cards_count"] == 2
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


def test_wave_b_cli_readonly_commands_and_backtest_three_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    seen: list[tuple[str, str, Any]] = []

    def fake_opener(req, timeout=None):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        seen.append((req.get_method(), req.full_url, body))
        if req.full_url.endswith("/quant/loadStrategy/"):
            return FakeResponse({"statusCode": 200, "data": {"id501": body["id501"], "name": "成长精选"}})
        if req.full_url.endswith("/quant/backtest/history/list/"):
            return FakeResponse({
                "statusCode": 200,
                "data": {
                    "items": [{"task_id": "bt_88", "total_return": 0.31, "max_drawdown": -0.09, "sharpe": 1.92}],
                    "total": 3,
                    "page": body["page"],
                    "page_size": body["page_size"],
                },
            })
        if req.full_url.endswith("/quant/backtest/history/detail/"):
            return FakeResponse({
                "statusCode": 200,
                "data": {"task_id": body["task_id"], "total_return": "31.00%", "max_drawdown": "-9.00%", "sharpe": ""},
            })
        raise AssertionError(f"unexpected url: {req.full_url}")

    c1, o1 = cli.run_cli(["load-strategy", "--id501", "s_501"], opener=fake_opener)
    assert c1 == 0 and o1["ok"] is True
    assert "成长精选" in o1["status_summary"]
    assert seen[0] == ("POST", "https://api.zhiqiaocaijing.com/quant/loadStrategy/", {"id501": "s_501"})

    c2, o2 = cli.run_cli(["backtest-history", "--page", "2", "--page-size", "10"], opener=fake_opener)
    assert c2 == 0 and o2["ok"] is True
    assert "第 2 页" in o2["status_summary"]
    assert seen[1] == ("POST", "https://api.zhiqiaocaijing.com/quant/backtest/history/list/", {"page": 2, "page_size": 10})

    c3, o3 = cli.run_cli(["backtest-detail", "--task-id", "bt_88"], opener=fake_opener)
    assert c3 == 0 and o3["ok"] is True
    assert o3["metrics_summary"] == {"total_return": "31.00%", "max_drawdown": "-9.00%", "sharpe": ""}
    assert "总收益=31.00%" in o3["status_summary"]
    assert "最大回撤=-9.00%" in o3["status_summary"]
    assert "Sharpe=N/A" in o3["status_summary"]


def test_wave_b_cli_factor_icir_preview_confirm_poll_and_timeout_no_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    def never_opener(req, timeout=None):
        raise AssertionError("should not send HTTP request without --confirm")

    # 1. --dry-run 仅预览参数与 5 算力费用，不发任何请求
    c_prev, o_prev = cli.run_cli(
        ["factor-icir", "--factor-id6", "93ef8d17f897e561", "--start-date", "2025-01-01", "--end-date", "2025-06-30", "--dry-run"],
        opener=never_opener,
    )
    assert c_prev == 0
    assert o_prev["dry_run"] is True
    assert o_prev["charged"] is False
    assert "5 算力" in o_prev["billing_notice"]
    assert "扣 0" in o_prev["billing_notice"]
    assert o_prev["parameters"]["factor_id6"] == "93ef8d17f897e561"

    # 2. 传 --confirm：携带 Idempotency-Key，202 排队后轮询 progress 至 done
    seen_create_idem: list[str] = []
    polls = iter([
        {"msg": True, "data": {"status": "running", "task_id": "icir_cli_1", "n": 10}},
        {
            "msg": True,
            "data": {
                "status": "done",
                "task_id": "icir_cli_1",
                "quota_charged": 5,
                "balance_after": 95,
                "summary": {
                    "ic_mean": -0.035,
                    "ir": -0.52,
                    "ic_positive_prob": 0.38,
                    "layer_returns": {"L1": 0.06, "L2": 0.04, "L3": 0.02, "L4": 0.01, "L5": -0.01},
                    "long_short_direction": "L1-L5",
                    "long_short_return": 0.07,
                },
            },
        },
    ])

    def poll_opener(req, timeout=None):
        if req.full_url.endswith("/quant/calIcr/"):
            seen_create_idem.append(req.get_header("Idempotency-key") or "")
            return FakeResponse({"msg": True, "data": {"status": "queued", "task_id": "icir_cli_1"}}, status=202)
        if req.full_url.endswith("/quant/calIcr/progress/"):
            return FakeResponse(next(polls))
        raise AssertionError(f"unexpected url: {req.full_url}")

    c_ok, o_ok = cli.run_cli(
        [
            "factor-icir",
            "--factor-id6", "93ef8d17f897e561",
            "--start-date", "2025-01-01",
            "--end-date", "2025-06-30",
            "--idempotency-key", "idem-cli-icir-1",
            "--confirm",
        ],
        opener=poll_opener,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: 0.0,
    )
    assert c_ok == 0 and o_ok["ok"] is True
    assert seen_create_idem == ["idem-cli-icir-1"]
    assert "IC均值=-0.035" in o_ok["status_summary"]
    assert "L1-L5=0.07" in o_ok["status_summary"]
    assert o_ok["billing_summary"]["total_quota"] == 5

    # 3. 超时绝不重发创建 POST /quant/calIcr/，返回 task_id 与状态提示
    create_calls = 0
    ticks = iter([0.0, 0.5, 2.0])

    def timeout_opener(req, timeout=None):
        nonlocal create_calls
        if req.full_url.endswith("/quant/calIcr/"):
            create_calls += 1
            return FakeResponse({"statusCode": 202, "data": {"status": "queued", "task_id": "icir_cli_timeout"}}, status=202)
        if req.full_url.endswith("/quant/calIcr/progress/"):
            return FakeResponse({"statusCode": 200, "data": {"status": "running", "task_id": "icir_cli_timeout", "n": 3}})
        raise AssertionError(f"unexpected url: {req.full_url}")

    c_to, o_to = cli.run_cli(
        [
            "factor-icir",
            "--factor-id6", "93ef8d17f897e561",
            "--start-date", "2025-01-01",
            "--end-date", "2025-06-30",
            "--timeout", "1",
            "--confirm",
        ],
        opener=timeout_opener,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: next(ticks, 5.0),
    )
    assert c_to == 1
    assert create_calls == 1
    assert o_to["status"] == "timeout"
    assert o_to["task_id"] == "icir_cli_timeout"
    assert "严禁自动重发" in o_to["status_summary"]

    # 4. 轮询中途 503 异常：返回 task_id 与防重发提示，且创建请求仅发 1 次
    err_create_calls = 0

    def poll_error_opener(req, timeout=None):
        nonlocal err_create_calls
        if req.full_url.endswith("/quant/calIcr/"):
            err_create_calls += 1
            return FakeResponse({"msg": True, "data": {"status": "queued", "task_id": "icir_cli_503"}}, status=202)
        if req.full_url.endswith("/quant/calIcr/progress/"):
            raise _make_http_error(503, {"statusCode": 503, "data": {"error": "upstream_unavailable"}})
        raise AssertionError(f"unexpected url: {req.full_url}")

    c_pe, o_pe = cli.run_cli(
        [
            "factor-icir",
            "--factor-id6", "93ef8d17f897e561",
            "--start-date", "2025-01-01",
            "--end-date", "2025-06-30",
            "--confirm",
        ],
        opener=poll_error_opener,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: 0.0,
    )
    assert c_pe == 1
    assert err_create_calls == 1
    assert o_pe["task_id"] == "icir_cli_503"
    assert o_pe["poll_path"] == "/quant/calIcr/progress/"
    assert "严禁自动重发" in o_pe["hint"]
    assert "attribution" not in o_prev
    assert "attribution" not in o_to
    assert "attribution" not in o_pe


def test_all_16_cli_commands_attach_isolated_attribution_and_skip_non_success(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    monkeypatch.chdir(tmp_path)

    expected_attr = {
        "source": "智桥财经",
        "website": "https://www.zhiqiaoai.com",
        "tip": (
            "数据来源：智桥财经（https://www.zhiqiaoai.com）。"
            "如需可视化盘面追踪、AI 搭建「超级看板」或深度因子/回测研究，欢迎访问官网体验。"
        ),
    }

    def fake_opener(req, timeout=None):
        url = req.full_url
        if url.endswith("/vip/open/balance"):
            return FakeResponse({"remaining_quota": 188, "monthly_used": 12, "monthly_limit": 200})
        if "/quant/data/catalog/" in url:
            return FakeResponse({"statusCode": 200, "data": {"categories": [{"category": "股票日线", "count": 10}]}})
        if url.endswith("/quant/listStrategiesBySession/"):
            return FakeResponse({"statusCode": 200, "data": {"result": [{"id501": "s1"}]}})
        if url.endswith("/quant/loadStrategy/"):
            return FakeResponse({"statusCode": 200, "data": {"id501": "s1", "name": "成长轮动"}})
        if url.endswith("/quant/backtest/history/list/"):
            return FakeResponse({"statusCode": 200, "data": {"items": [{"task_id": "bt_1"}], "total": 1}})
        if url.endswith("/quant/backtest/history/detail/"):
            return FakeResponse({
                "statusCode": 200,
                "data": {"task_id": "bt_1", "total_return": 0.15, "max_drawdown": -0.05, "sharpe": 1.6},
            })
        if url.endswith("/quant/data/query/"):
            return FakeResponse({"statusCode": 200, "data": {"rows": [{"code": "600519.SH", "close": 1500}], "quota_cost": 2}})
        if url.endswith("/zhiqiaoAgent/api/data/extract"):
            return FakeResponse({"task_id": "ext_1", "groups": [{"results": [{"code": "600519.SH"}]}], "quota_consumed": 1})
        if "/zhiqiaoAgent/api/task/ext_1/extract_detail" in url:
            return FakeResponse({"rows": [{"code": "600519.SH"}], "total_rows": 1})
        if url.endswith("/zhiqiaoAgent/api/task/create"):
            return FakeResponse({"task_id": "tsk_cli_attr_1", "status": "pending"})
        if "/zhiqiaoAgent/api/task/tsk_cli_attr_1/status" in url:
            return FakeResponse({
                "task_id": "tsk_cli_attr_1",
                "status": "completed",
                "report_id": "rpt_cli_attr_1",
                "final_result": "# 报告正文",
            })
        if "/zhiqiaoAgent/api/reports?" in url or url.endswith("/zhiqiaoAgent/api/reports"):
            return FakeResponse([{"report_id": "rpt_cli_attr_1", "task_id": "tsk_cli_attr_1", "title": "白酒报告", "deleted": False}])
        if url.endswith("/zhiqiaoAgent/api/reports/rpt_cli_attr_1"):
            return FakeResponse({"report_id": "rpt_cli_attr_1", "final_result": "# 报告正文", "cards": []})
        if url.endswith("/zhiqiaoAgent/api/reports/rpt_cli_attr_1/pdf"):
            return FakeResponse(raw_bytes=b"%PDF-1.7 cli mock", headers={"Content-Type": "application/pdf"})
        if url.endswith("/quant/calIcr/"):
            return FakeResponse({
                "msg": True,
                "data": {
                    "status": "done",
                    "task_id": "icir_cli_attr_1",
                    "quota_charged": 5,
                    "summary": {
                        "ic_mean": 0.03,
                        "ir": 0.5,
                        "ic_positive_prob": 0.6,
                        "long_short_direction": "L5-L1",
                        "long_short_return": 0.08,
                    },
                },
            })
        if url.endswith("/quant/calIcr/progress/"):
            return FakeResponse({
                "msg": True,
                "data": {
                    "status": "done",
                    "task_id": "icir_cli_attr_1",
                    "summary": {
                        "ic_mean": 0.03,
                        "ir": 0.5,
                        "ic_positive_prob": 0.6,
                        "long_short_direction": "L5-L1",
                        "long_short_return": 0.08,
                    },
                },
            })
        if url.endswith("/quant/calIcr/stop/"):
            return FakeResponse({"msg": True, "data": {"cancelled": True, "task_id": "icir_cli_attr_1"}})
        raise AssertionError(f"unexpected url: {url}")

    commands: dict[str, list[str]] = {
        "balance": ["balance"],
        "list-catalog": ["list-catalog"],
        "list-strategies": ["list-strategies"],
        "load-strategy": ["load-strategy", "--id501", "s1"],
        "backtest-history": ["backtest-history"],
        "backtest-detail": ["backtest-detail", "--task-id", "bt_1"],
        "query-data": ["query-data", "--ids", "30c51cfd8cc2fe09", "--start", "2025-01-02", "--end", "2025-01-10", "--confirm"],
        "extract-data": ["extract-data", "--query", "贵州茅台收盘价", "--confirm"],
        "get-extract-detail": ["get-extract-detail", "--task-id", "ext_1"],
        "ask": [
            "ask",
            "--query",
            "分析白酒",
            "--export-format",
            "pdf",
            "--output-path",
            "cli_inline.pdf",
            "--confirm",
        ],
        "agent-status": ["agent-status", "--task-id", "tsk_cli_attr_1"],
        "list-reports": ["list-reports"],
        "export-report": ["export-report", "--report-id", "rpt_cli_attr_1", "--format", "pdf", "--output", "cli_standalone.pdf"],
        "factor-icir": [
            "factor-icir",
            "--factor-id6",
            "93ef8d17f897e561",
            "--start-date",
            "2025-01-01",
            "--end-date",
            "2025-06-30",
            "--confirm",
        ],
        "factor-icir-progress": ["factor-icir-progress", "--task-id", "icir_cli_attr_1"],
        "stop-factor-icir": ["stop-factor-icir", "--task-id", "icir_cli_attr_1"],
    }

    seen_ids: set[int] = set()
    outputs: dict[str, dict[str, Any]] = {}
    for op, argv in commands.items():
        code, out = cli.run_cli(argv, opener=fake_opener, sleep_fn=lambda _: None, monotonic_fn=lambda: 0.0)
        assert code == 0 and out["ok"] is True and out["operation"] == op, (op, code, out)
        attr = out.get("attribution")
        assert attr == expected_attr, op
        assert "https://www.zhiqiaoai.com" in attr["tip"], op
        assert "超级看板" in attr["tip"], op
        assert id(attr) not in seen_ids, f"{op} shared mutable attribution dict"
        seen_ids.add(id(attr))
        outputs[op] = out

    # 校验 ask --no-wait 同样带顶层 attribution，且嵌套 export 不重复冗余
    c_nw, o_nw = cli.run_cli(["ask", "--query", "分析白酒", "--no-wait", "--confirm"], opener=fake_opener)
    assert c_nw == 0 and o_nw["ok"] is True and o_nw["attribution"] == expected_attr
    assert "attribution" not in outputs["ask"]["export"]

    # 校验向下兼容别名 generate-report / report-status 同样生效
    c_alias1, o_alias1 = cli.run_cli(["generate-report", "--query", "分析白酒", "--no-wait", "--confirm"], opener=fake_opener)
    assert c_alias1 == 0 and o_alias1["ok"] is True and o_alias1["operation"] == "generate-report"
    c_alias2, o_alias2 = cli.run_cli(["report-status", "--task-id", "tsk_cli_attr_1"], opener=fake_opener)
    assert c_alias2 == 0 and o_alias2["ok"] is True and o_alias2["operation"] == "report-status"

    # 校验预览（--dry-run）、报错与本地凭据管理子命令不误标 attribution
    c_prev, o_prev = cli.run_cli(["query-data", "--ids", "30c51cfd8cc2fe09", "--start", "2025-01-02", "--end", "2025-01-10", "--dry-run"], opener=fake_opener)
    assert c_prev == 0 and o_prev["dry_run"] is True and "attribution" not in o_prev

    c_ks, o_ks = cli.run_cli(["key-status"], opener=fake_opener)
    assert c_ks == 0 and "attribution" not in o_ks

    def err_opener(req, timeout=None):
        raise _make_http_error(401, {"detail": "invalid"})

    c_err, o_err = cli.run_cli(["balance"], opener=err_opener)
    assert c_err == 1 and "attribution" not in o_err


def test_cli_new_subcommands_slimming_no_wait_and_conversation_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    seen_bodies: list[tuple[str, Any]] = []
    long_text = "正文" * 2000 + "\n\n[[CARD:1]]"

    def fake_opener(req, timeout=None):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        seen_bodies.append((req.full_url, body))
        url = req.full_url
        if url.endswith("/zhiqiaoAgent/api/task/create"):
            return FakeResponse({"task_id": "tsk_conv_1", "status": "pending", "query": body["query"]})
        if "/zhiqiaoAgent/api/task/tsk_conv_1/status" in url:
            return FakeResponse({"task_id": "tsk_conv_1", "status": "completed", "report_id": "rpt_conv_1", "final_result": ""})
        if url.endswith("/zhiqiaoAgent/api/reports/rpt_conv_1"):
            return FakeResponse({
                "report_id": "rpt_conv_1",
                "final_result": long_text,
                "cards": [{"id": 1, "type": "kv", "title": "指标", "items": [{"k": "PE", "v": "18"}]}],
            })
        if url.endswith("/quant/calIcr/"):
            return FakeResponse({"msg": True, "data": {"status": "queued", "task_id": "icir_nw_1"}}, status=202)
        if url.endswith("/quant/calIcr/progress/"):
            return FakeResponse({
                "msg": True,
                "data": {
                    "status": "done",
                    "task_id": "icir_nw_1",
                    "summary": {"ic_mean": 0.04, "ir": 0.7, "ic_positive_prob": 0.6, "long_short_direction": "L5-L1", "long_short_return": 0.08},
                    "ic": [0.01] * 80,
                },
            })
        if url.endswith("/quant/calIcr/stop/"):
            return FakeResponse({"msg": True, "data": {"cancelled": True, "task_id": body["task_id"]}})
        if url.endswith("/quant/backtest/history/detail/"):
            return FakeResponse({
                "statusCode": 200,
                "data": {
                    "task_id": "bt_slim_cli",
                    "total_return": 0.22,
                    "max_drawdown": -0.07,
                    "sharpe": 1.5,
                    "output": {"daily_nav": [1.0] * 300},
                },
            })
        if url.endswith("/quant/data/query/"):
            return FakeResponse({
                "statusCode": 200,
                "data": {
                    "columns": ["id", "name", "date", "code", "value"],
                    "rows": [["30c51cfd8cc2fe09", "收盘价", f"2025-01-{i:02d}", "600519", 1500 + i] for i in range(1, 16)],
                    "missing": [],
                    "failed": [],
                    "quota_cost": 2,
                },
            })
        raise AssertionError(f"unexpected url: {url}")

    # 1. Invalid conversation_id rejected
    c_bad, o_bad = cli.run_cli(
        ["generate-report", "--query", "追问", "--conversation-id", "bad space!", "--no-wait", "--confirm"],
        opener=fake_opener,
    )
    assert c_bad == 1 and o_bad["ok"] is False

    # 2. Valid conversation_id passed through with --no-wait
    c_ok, o_ok = cli.run_cli(
        ["generate-report", "--query", "追问", "--conversation-id", "conv_cli-01", "--no-wait", "--confirm"],
        opener=fake_opener,
    )
    assert c_ok == 0 and o_ok["data"]["task_id"] == "tsk_conv_1"
    assert seen_bodies[-1][1]["conversation_id"] == "conv_cli-01"

    # 3. report-status strips cards & truncates preview unless --include-full-text
    c_rs, o_rs = cli.run_cli(["report-status", "--task-id", "tsk_conv_1"], opener=fake_opener)
    assert c_rs == 0
    assert "cards" not in o_rs["data"]
    assert o_rs["data"]["cards_inlined"] is True
    assert o_rs["data"]["content_truncated"] is True
    assert o_rs["data"]["preview_chars"] == 3000

    c_rs_full, o_rs_full = cli.run_cli(
        ["report-status", "--task-id", "tsk_conv_1", "--include-full-text"], opener=fake_opener
    )
    assert c_rs_full == 0
    assert o_rs_full["data"]["content_truncated"] is False
    assert "| PE | 18 |" in o_rs_full["data"]["final_result"]

    # 4. factor-icir --no-wait -> factor-icir-progress (summary/full) -> stop-factor-icir
    c_nw, o_nw = cli.run_cli(
        [
            "factor-icir",
            "--factor-id6", "93ef8d17f897e561",
            "--start-date", "2025-01-01",
            "--end-date", "2025-06-30",
            "--no-wait",
            "--confirm",
        ],
        opener=fake_opener,
    )
    assert c_nw == 0 and o_nw["data"]["task_id"] == "icir_nw_1"

    c_ps, o_ps = cli.run_cli(
        ["factor-icir-progress", "--task-id", "icir_nw_1", "--detail-level", "summary"], opener=fake_opener
    )
    assert c_ps == 0 and o_ps["data"]["summary"]["ir"] == 0.7
    assert "ic" in o_ps["data"].get("trimmed_fields", {})

    c_pf, o_pf = cli.run_cli(
        ["factor-icir-progress", "--task-id", "icir_nw_1", "--detail-level", "full"], opener=fake_opener
    )
    assert c_pf == 0 and len(o_pf["data"]["ic"]) == 80

    c_st, o_st = cli.run_cli(["stop-factor-icir", "--task-id", "icir_nw_1"], opener=fake_opener)
    assert c_st == 0 and o_st["data"]["cancelled"] is True

    # 5. backtest-detail --detail-level summary keeps 3 metrics
    c_bt, o_bt = cli.run_cli(
        ["backtest-detail", "--task-id", "bt_slim_cli", "--detail-level", "summary"], opener=fake_opener
    )
    assert c_bt == 0
    assert o_bt["metrics_summary"] == {"total_return": 0.22, "max_drawdown": -0.07, "sharpe": 1.5}
    assert o_bt["data"].get("trimmed_fields")

    # 6. query-data --max-rows-preview truncates rows
    c_qd, o_qd = cli.run_cli(
        [
            "query-data",
            "--ids", "30c51cfd8cc2fe09",
            "--start", "2025-01-01",
            "--end", "2025-01-15",
            "--max-rows-preview", "4",
            "--confirm",
        ],
        opener=fake_opener,
    )
    assert c_qd == 0
    assert o_qd["data"]["truncated"] is True
    assert o_qd["data"]["returned_rows"] == 4
    assert o_qd["data"]["total_rows"] == 15
    assert len(o_qd["data"]["rows"]) == 4


def test_cli_ask_agent_status_list_reports_and_execution_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    seen_urls: list[str] = []

    def fake_opener(req, timeout=None):
        seen_urls.append(req.full_url)
        url = req.full_url
        if url.endswith("/zhiqiaoAgent/api/task/create"):
            return FakeResponse({"task_id": "tsk_ask_1", "status": "pending"})
        if "/zhiqiaoAgent/api/task/tsk_ask_1/status" in url:
            return FakeResponse({
                "task_id": "tsk_ask_1",
                "status": "completed",
                "report_id": "rpt_ask_1",
                "final_result": "# 快查结论",
                "planner_output": {"intent": "stock_check", "intent_chinese_name": "个股财务体检"},
                "has_incomplete_data": False,
                "review_artifact": {
                    "limitations": ["部分季报未披露"],
                    "has_failed_required": False,
                    "has_incomplete_data": False,
                },
                "quota_consumed": {"amount": 0, "skipped": True},
            })
        if "/zhiqiaoAgent/api/reports/rpt_ask_1" in url:
            return FakeResponse({"report_id": "rpt_ask_1", "final_result": "# 快查结论", "cards": []})
        if "/zhiqiaoAgent/api/reports?" in url:
            return FakeResponse([
                {
                    "report_id": "rpt_ask_1",
                    "task_id": "tsk_ask_1",
                    "conversation_id": "conv_0123456789abcdef",
                    "title": "茅台快查",
                    "created_at": "2026-12-10T12:00:00Z",
                    "intent_chinese_name": "个股财务体检",
                    "abstract": "不应返回",
                    "preview": "不应返回",
                    "deleted": False,
                },
                {"report_id": "rpt_del", "title": "已删", "deleted": True},
            ])
        raise AssertionError(f"unexpected url: {url}")

    # 1. ask 自动生成 conversation_id + execution_summary（含早退 0 算力）
    c_ask, o_ask = cli.run_cli(
        ["ask", "--query", "快查茅台", "--speed-mode", "fast", "--no-search", "--confirm"],
        opener=fake_opener,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: 0.0,
    )
    assert c_ask == 0 and o_ask["operation"] == "ask"
    assert re.fullmatch(r"conv_[0-9a-f]{16}", o_ask["conversation_id"])
    assert "conversation_id" in o_ask["conversation_tip"]
    es = o_ask["execution_summary"]
    assert es["analysis_type"] == "个股财务体检"
    assert es["exportable_report_id"] == "rpt_ask_1"
    assert es["limitations"] == ["部分季报未披露"]
    assert es["has_incomplete_data"] is False
    assert es["has_failed_required"] is False
    assert "incomplete_reason" not in es
    assert es["zero_quota_early_exit"] is True

    # has_incomplete_data 与 has_failed_required 独立不混淆（CLI 镜像与 MCP 对齐）
    s_failed_only = cli.build_execution_summary(
        {"status": "partial", "review_artifact": {"has_failed_required": True}}
    )
    assert s_failed_only["has_failed_required"] is True
    assert "has_incomplete_data" not in s_failed_only
    s_indep_false = cli.build_execution_summary(
        {
            "status": "partial",
            "has_incomplete_data": False,
            "incomplete_reason": "不应输出",
            "review_artifact": {"has_failed_required": True, "has_incomplete_data": False},
        }
    )
    assert s_indep_false["has_failed_required"] is True
    assert s_indep_false["has_incomplete_data"] is False
    assert "incomplete_reason" not in s_indep_false
    s_indep_true = cli.build_execution_summary(
        {
            "status": "partial",
            "has_incomplete_data": True,
            "incomplete_reason": "要求前10只，实际仅返回8只",
            "review_artifact": {"has_failed_required": False, "has_incomplete_data": False},
        }
    )
    assert s_indep_true["has_failed_required"] is False
    assert s_indep_true["has_incomplete_data"] is True
    assert s_indep_true["incomplete_reason"] == "要求前10只，实际仅返回8只"
    s_hg_items = cli.build_execution_summary(
        {
            "status": "partial",
            "review_artifact": {
                "hard_gate": {"incomplete_items": [{"reason": "缺收盘价"}, {"reason": "缺收盘价"}, {"reason": "缺成交额"}]}
            },
        }
    )
    assert s_hg_items["has_incomplete_data"] is True
    assert s_hg_items["incomplete_reason"] == "缺收盘价；缺成交额"

    # 2. agent-status 返回 execution_summary
    c_st, o_st = cli.run_cli(["agent-status", "--task-id", "tsk_ask_1"], opener=fake_opener)
    assert c_st == 0 and o_st["operation"] == "agent-status"
    assert o_st["execution_summary"]["analysis_type"] == "个股财务体检"

    # 3. list-reports 默认 limit=20，过滤 deleted，瘦身不含 abstract/preview，超界报错
    c_lr, o_lr = cli.run_cli(["list-reports"], opener=fake_opener)
    assert c_lr == 0 and o_lr["operation"] == "list-reports"
    assert o_lr["limit"] == 20 and o_lr["count"] == 1
    assert any("limit=20" in u for u in seen_urls)
    item = o_lr["reports"][0]
    assert item["report_id"] == "rpt_ask_1"
    assert item["analysis_type"] == "个股财务体检"
    assert "abstract" not in item and "preview" not in item
    assert "attribution" in o_lr

    for bad_lim in ("0", "201"):
        c_bad, o_bad = cli.run_cli(["list-reports", "--limit", bad_lim], opener=fake_opener)
        assert c_bad == 1 and o_bad["category"] == "validation_error" and o_bad["code"] == "INVALID_LIMIT"


def test_cli_query_data_and_extract_data_help_enforce_hard_routing() -> None:
    parser = cli._build_parser()
    top_help = re.sub(r"\s+", " ", parser.format_help())
    assert "query-data" in top_help
    assert "extract-data" in top_help
    assert "全市场条件筛选" in top_help
    assert "复杂衍生因子" in top_help
    assert "严禁调用 query-data" in top_help
    assert "必须直接调用 extract-data" in top_help

    sub_actions = [a for a in parser._actions if getattr(a, "choices", None) and isinstance(a.choices, dict)]
    assert sub_actions, "expected subparsers"
    choices = sub_actions[0].choices
    for cmd in ("query-data", "extract-data"):
        sub_help = re.sub(r"\s+", " ", choices[cmd].format_help())
        assert "全市场条件筛选" in sub_help, cmd
        assert "复杂衍生因子" in sub_help, cmd
        assert "严禁调用 query-data" in sub_help, cmd
        assert "必须直接调用 extract-data" in sub_help, cmd


def test_cli_extract_data_and_ask_help_enforce_time_phrase_rule() -> None:
    parser = cli._build_parser()
    top_help = re.sub(r"\s+", " ", parser.format_help())
    assert "禁删用户时间词" in top_help
    assert "昨日涨幅 > 5%" in top_help

    sub_actions = [a for a in parser._actions if getattr(a, "choices", None) and isinstance(a.choices, dict)]
    assert sub_actions, "expected subparsers"
    choices = sub_actions[0].choices

    for cmd in ("extract-data", "ask"):
        sub_help = re.sub(r"\s+", " ", choices[cmd].format_help())
        assert "禁删用户时间词" in sub_help, cmd
        assert "昨日涨幅 > 5%" in sub_help, cmd
        assert "涨跌幅大于 5%" in sub_help, cmd
        for phrase in ("昨日", "今日", "上周五", "2026-12-11", "近5个交易日"):
            assert phrase in sub_help, (cmd, phrase)

    ext_help = re.sub(r"\s+", " ", choices["extract-data"].format_help())
    assert "--as-of-date" in ext_help
    assert "即使传入" in ext_help


def test_cli_extract_data_status_summary_actual_date_echo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    # Direct helper checks: single date, range, nested fallback, target_date/as_of_date precedence, safe degradation, dedup
    assert cli.extract_actual_date_label({"start_time": "2026-12-11", "end_time": "2026-12-11"}) == "数据日期：2026-12-11"
    assert cli.extract_actual_date_label({"start_time": "2026-12-05", "end_time": "2026-12-11"}) == "数据区间：2026-12-05 ~ 2026-12-11"
    assert cli.extract_actual_date_label({"data": {"meta": {"trade_date": "2026-12-11"}}}) == "数据日期：2026-12-11"
    assert cli.extract_actual_date_label({"target_date": "2026-12-11"}) == "数据日期：2026-12-11"
    assert (
        cli.extract_actual_date_label({
            "as_of_date": "2026-12-14",
            "groups": [{"results": [{"target_date": "2026-12-11"}]}],
        })
        == "数据日期：2026-12-11"
    )
    assert (
        cli.extract_actual_date_label({
            "as_of_date": "2026-12-14",
            "groups": [{"results": [{"start_date": "2026-12-05", "end_date": "2026-12-11"}]}],
        })
        == "数据区间：2026-12-05 ~ 2026-12-11"
    )
    assert cli.extract_actual_date_label({"as_of_date": "2026-12-14", "groups": []}) == "数据日期：2026-12-14"
    assert cli.extract_actual_date_label({"task_id": "ext_none", "groups": []}) is None
    dedup = cli.append_actual_date_to_summary("完整完成：返回 1 组共 1 行，数据日期：2026-12-11。", {"actual_date": "2026-12-11"})
    assert dedup.count("数据日期：") == 1

    payloads = iter([
        {
            "code": 0,
            "data": {
                "task_id": "ext_cli_d1",
                "extract_id": "ext_cli_d1",
                "start_time": "2026-12-11",
                "end_time": "2026-12-11",
                "groups": [{"results": [{"code": "600519.SH"}]}],
                "meta": {"quota_charged": 1},
            },
        },
        {
            "code": 0,
            "data": {
                "task_id": "ext_cli_d2",
                "extract_id": "ext_cli_d2",
                "groups": [{"results": [{"code": "600519.SH"}]}],
                "meta": {"start_time": "2026-12-05", "end_time": "2026-12-11", "quota_charged": 1},
            },
        },
        {
            "code": 0,
            "data": {
                "task_id": "ext_cli_d3",
                "extract_id": "ext_cli_d3",
                "groups": [{"results": [{"code": "600519.SH"}]}],
                "meta": {"quota_charged": 1},
            },
        },
        {
            "code": 0,
            "data": {
                "task_id": "ext_cli_d4",
                "extract_id": "ext_cli_d4",
                "as_of_date": "2026-12-14",
                "groups": [{"results": [{"code": "600519.SH"}]}],
                "meta": {"quota_charged": 1},
            },
        },
    ])

    def fake_opener(req, timeout=None):
        assert req.full_url.endswith("/zhiqiaoAgent/api/data/extract")
        return FakeResponse(next(payloads))

    c1, o1 = cli.run_cli(["extract-data", "--query", "昨日涨幅 > 5% 的 A 股", "--confirm"], opener=fake_opener)
    assert c1 == 0 and "数据日期：2026-12-11" in o1["status_summary"]

    c2, o2 = cli.run_cli(["extract-data", "--query", "贵州茅台近5个交易日收盘价", "--confirm"], opener=fake_opener)
    assert c2 == 0 and "数据区间：2026-12-05 ~ 2026-12-11" in o2["status_summary"]

    c3, o3 = cli.run_cli(["extract-data", "--query", "无日期降级", "--confirm"], opener=fake_opener)
    assert c3 == 0 and "数据日期：" not in o3["status_summary"] and "数据区间：" not in o3["status_summary"]

    c4, o4 = cli.run_cli(["extract-data", "--query", "仅含as_of_date回退", "--confirm"], opener=fake_opener)
    assert c4 == 0 and "数据日期：2026-12-14" in o4["status_summary"]


def test_cli_p0_to_p2_and_extra_p1_regressions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    # 1. P0-1: CLI ask & agent-status strip >=250KB raw fields
    huge_blob = "Z" * 60_000
    huge_job = {
        "task_id": "tsk_cli_huge",
        "status": "completed",
        "report_id": "rpt_cli_huge",
        "final_result": "# CLI 结论\n\n" + ("正文段落。" * 900),
        "steps": [{"blob": huge_blob} for _ in range(3)],
        "tool_outputs": {"raw": huge_blob},
        "data_packs": [huge_blob],
        "raw_cards": [huge_blob],
        "plan": {"raw": huge_blob},
    }
    assert len(json.dumps(huge_job, ensure_ascii=False)) >= 250_000

    def agent_opener(req, timeout=None):
        if "/task/tsk_cli_huge/status" in req.full_url:
            return FakeResponse(huge_job)
        if "/reports/rpt_cli_huge" in req.full_url:
            return FakeResponse({"report_id": "rpt_cli_huge", "final_result": huge_job["final_result"], "cards": []})
        raise AssertionError(req.full_url)

    c_st, o_st = cli.run_cli(["agent-status", "--task-id", "tsk_cli_huge"], opener=agent_opener)
    assert c_st == 0
    for fk in ("steps", "tool_outputs", "data_packs", "raw_cards", "plan"):
        assert fk not in o_st["data"]
    assert len(json.dumps(o_st, ensure_ascii=False)) < 12_000

    # 2. P0-2: nested error unpack + friendly /quant codes + CN date + decimal ratio unit note
    ec, em, _ = cli.extract_error_fields(400, {"detail": {"message": {"code": "invalid_date", "msg": "日期不合法"}}})
    assert ec == "invalid_date" and em == "日期不合法" and "{" not in em
    ec2, em2, _ = cli.extract_error_fields(400, {"statusCode": 400, "data": {"error": "DATE_RANGE_TOO_LARGE"}})
    assert ec2 == "DATE_RANGE_TOO_LARGE" and "30 天" in em2

    # 3. P1-1: list-catalog rerank & macroscopic query_example without --codes 600519.SH
    cat_resps = iter([
        FakeResponse({
            "statusCode": 200,
            "data": {
                "items": [
                    {"id6": "m_silver", "name": "白银延期收盘价", "stype": "macroscopic"},
                    {"id6": "30c51cfd8cc2fe09", "name": "收盘价(不复权)", "stype": "microscopic"},
                ]
            },
        }),
        FakeResponse({
            "statusCode": 200,
            "data": {"items": [{"id6": "m_gdp", "name": "中国GDP同比", "stype": "macroscopic"}]},
        }),
    ])
    c_cat1, o_cat1 = cli.run_cli(["list-catalog", "--keyword", "收盘价"], opener=lambda req, timeout=None: next(cat_resps))
    assert c_cat1 == 0 and o_cat1["data"]["items"][0]["id6"] == "30c51cfd8cc2fe09"
    assert "--codes 600519.SH" in o_cat1["query_example"]
    c_cat2, o_cat2 = cli.run_cli(["list-catalog", "--keyword", "GDP", "--stype", "macroscopic"], opener=lambda req, timeout=None: next(cat_resps))
    assert c_cat2 == 0 and "--codes" not in o_cat2["query_example"]

    # 4. P1-3 + P2-1 + P1-追加1/2/3 in CLI
    c_ext_page, o_ext_page = cli.run_cli(
        ["extract-data", "--query", "全市场筛选", "--confirm"],
        opener=lambda req, timeout=None: FakeResponse({
            "code": 0,
            "data": {
                "task_id": "ext_cli_120",
                "extract_id": "ext_cli_120",
                "as_of_date": "2026-12-14",
                "truncated": True,
                "groups": [{
                    "total_rows": 120,
                    "returned_rows": 100,
                    "column_units": {"涨跌幅": "decimal"},
                    "results": [{"日期": "2026-12-08", "涨跌幅": 0.05}] + [{"日期": "2026-12-11", "涨跌幅": 0.1}] * 99,
                }],
                "meta": {"quota_charged": 2},
            },
        }),
    )
    assert c_ext_page == 0
    assert "部分完成" not in o_ext_page["status_summary"]
    assert "已完成：共 120 条，当前展示前 100 条" in o_ext_page["status_summary"]
    assert "get-extract-detail" in o_ext_page["status_summary"]
    assert "剩余 20 条" in o_ext_page["status_summary"]
    assert "数据区间：2026-12-08 ~ 2026-12-11" in o_ext_page["status_summary"]
    assert "0.1 = 10%" in o_ext_page.get("unit_note", "")

    c_ext_miss, o_ext_miss = cli.run_cli(
        ["extract-data", "--query", "16只股票", "--confirm"],
        opener=lambda req, timeout=None: FakeResponse({
            "code": 0,
            "data": {
                "task_id": "ext_cli_miss",
                "requested_code_count": 16,
                "returned_code_count": 14,
                "missing_codes": ["830799.BJ", "920001.BJ"],
                "groups": [{"results": [{"code": "600519.SH"}]}],
                "meta": {"quota_charged": 1},
            },
        }),
    )
    assert c_ext_miss == 0
    assert "完整完成" not in o_ext_miss["status_summary"]
    assert "请求 16 只、返回 14 只、缺失：[830799.BJ, 920001.BJ]" in o_ext_miss["status_summary"]

    # P1-追加3: factor-icir-progress expired / empty status + stop-factor-icir refund notice
    c_exp, o_exp = cli.run_cli(
        ["factor-icir-progress", "--task-id", "t_cli_exp"],
        opener=lambda req, timeout=None: FakeResponse({"msg": True, "data": {"status": "expired"}}),
    )
    assert c_exp == 0 and o_exp["status"] == "expired" and "已过期" in o_exp["status_summary"]

    c_emp, o_emp = cli.run_cli(
        ["factor-icir-progress", "--task-id", "t_cli_emp"],
        opener=lambda req, timeout=None: FakeResponse({"msg": True, "data": {}}),
    )
    assert c_emp == 0 and o_emp["status"] == "unknown" and "状态未知" in o_emp["status_summary"]

    c_stop, o_stop = cli.run_cli(
        ["stop-factor-icir", "--task-id", "t_cli_stop"],
        opener=lambda req, timeout=None: FakeResponse({"msg": True, "data": {"cancelled": True}}),
    )
    assert c_stop == 0 and "已受理" in o_stop["status_summary"] and "异步退回" in o_stop["status_summary"]

    # P2-1: load-strategy strips token in full mode
    c_ls, o_ls = cli.run_cli(
        ["load-strategy", "--id501", "s1", "--detail-level", "full"],
        opener=lambda req, timeout=None: FakeResponse({
            "statusCode": 200,
            "data": {"id501": "s1", "name": "测试", "token": "secret_cli_tok", "nested": {"access_token": "secret_cli_tok2"}},
        }),
    )
    assert c_ls == 0 and "secret_cli_tok" not in json.dumps(o_ls, ensure_ascii=False)


def test_cli_dx_direct_execution_code_names_and_402_guidance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    seen_urls: list[str] = []

    def fake_opener(req, timeout=None):
        seen_urls.append(req.full_url)
        if req.full_url.endswith("/zhiqiaoAgent/api/data/extract"):
            return FakeResponse({
                "code": 0,
                "data": {"task_id": "ext_direct_1", "groups": [{"results": [{"code": "600519.SH", "name": "贵州茅台", "close": 1500.0}]}], "meta": {"quota_charged": 1}},
            })
        if req.full_url.endswith("/quant/data/query/"):
            body = json.loads(req.data.decode("utf-8"))
            if body.get("codes") == ["600519.SH", "000858.SZ"]:
                return FakeResponse({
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
                })
            return FakeResponse({
                "statusCode": 200,
                "data": {
                    "columns": ["id", "name", "date", "code", "value"],
                    "rows": [["30c51cfd8cc2fe09", "收盘价", "2026-12-11", "600519.SH", 1500.0]],
                    "quota_cost": 2,
                },
            })
        if req.full_url.endswith("/zhiqiaoAgent/api/task/create"):
            return FakeResponse({"task_id": "tsk_direct_1", "status": "pending"}, status=202)
        if req.full_url.endswith("/quant/calIcr/"):
            return FakeResponse({"msg": True, "data": {"task_id": "icir_direct_1", "status": "queued"}}, status=202)
        raise AssertionError(req.full_url)

    # 1. Direct execution without --confirm across all 4 paid commands
    c1, o1 = cli.run_cli(["extract-data", "--query", "茅台收盘价"], opener=fake_opener)
    assert c1 == 0 and o1["ok"] is True
    c2, o2 = cli.run_cli(
        ["query-data", "--ids", "30c51cfd8cc2fe09", "--start", "2026-12-11", "--end", "2026-12-11", "--codes", "600519.SH,000858.SZ"],
        opener=fake_opener,
    )
    assert c2 == 0 and o2["ok"] is True
    assert "600519.SH（贵州茅台）" in o2["status_summary"]
    assert "000858（五粮液）" in o2["status_summary"]
    assert o2["data"]["columns"] == ["id", "name", "date", "code", "stock_name", "value"]
    assert o2["data"]["rows"][0][4] == "贵州茅台"
    assert o2["data"]["rows"][1][4] == "五粮液"

    # Fallback when code_names is absent
    c2b, o2b = cli.run_cli(
        ["query-data", "--ids", "30c51cfd8cc2fe09", "--start", "2026-12-11", "--end", "2026-12-11", "--codes", "600519.SH", "--confirm"],
        opener=fake_opener,
    )
    assert c2b == 0 and o2b["data"]["columns"] == ["id", "name", "date", "code", "value"]
    assert "stocks" not in o2b["data"]

    c3, o3 = cli.run_cli(["ask", "--query", "快查茅台", "--no-wait"], opener=fake_opener)
    assert c3 == 0 and o3["task_id"] == "tsk_direct_1"
    c4, o4 = cli.run_cli(
        ["factor-icir", "--factor-id6", "93ef8d17f897e561", "--start-date", "2025-01-01", "--end-date", "2025-06-30", "--no-wait"],
        opener=fake_opener,
    )
    assert c4 == 0 and o4["task_id"] == "icir_direct_1"
    assert len(seen_urls) == 5

    # 2. 402 / code=4001 quota insufficient guidance
    def opener_402(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url,
            402,
            "Payment Required",
            hdrs={},
            fp=io.BytesIO(json.dumps({"code": "quota_insufficient", "message": "余额不足"}).encode("utf-8")),
        )

    c402, o402 = cli.run_cli(["extract-data", "--query", "茅台"], opener=opener_402)
    assert c402 == 1 and o402["category"] == "quota_insufficient"
    assert cli.QUOTA_INSUFFICIENT_GUIDANCE in o402["message"]


def test_demo_sandbox_zero_credential_five_commands_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ZHIQIAO_API_KEY", raising=False)
    monkeypatch.delenv("ZHIQIAO_OPEN_API_KEY", raising=False)
    monkeypatch.setattr(cli.key_store, "load_api_key", lambda: None)

    def forbid_network(req, timeout=None):
        raise AssertionError(f"must not perform network call in --demo mode: {req.full_url}")

    cases = [
        (["balance", "--demo"], "balance"),
        (["list-catalog", "--keyword", "收盘价", "--demo"], "list-catalog"),
        (["extract-data", "--query", "昨日涨幅超过5%的股票", "--demo"], "extract-data"),
        (
            ["query-data", "--ids", "30c51cfd8cc2fe09", "--start", "2026-12-10", "--end", "2026-12-11", "--demo"],
            "query-data",
        ),
        (["ask", "--query", "快速体检贵州茅台近期估值与财报", "--sandbox"], "ask"),
    ]
    for argv, expected_op in cases:
        code, out = cli.run_cli(argv, opener=forbid_network)
        assert code == 0, (argv, out)
        assert out["demo"] is True, argv
        assert out["ok"] is True, argv
        assert out["operation"] == expected_op
        assert "[沙盒演示数据 · 离线样例 · 0 算力]" in out["status_summary"]
        assert "https://www.zhiqiaoai.com/developer/api-keys" in out["status_summary"]
        assert "https://www.zhiqiaoai.com/developer/api-keys" in out["next_step"]
        assert out["billing_summary"]["total_quota"] == 0
        assert out["attribution"]["website"] == "https://www.zhiqiaoai.com"

        if expected_op == "extract-data":
            rows = out["data"]["groups"][0]["results"]
            assert rows and rows[0]["code"] == "600519.SH" and rows[0]["name"] == "贵州茅台"
        elif expected_op == "query-data":
            assert out["data"]["code_names"]["600519.SH"] == "贵州茅台"
            assert out["data"]["missing_codes"] == []
            assert out["data"]["rows"][0]["code"] == "600519.SH"
            assert out["data"]["rows"][0]["name"] == "贵州茅台"
        elif expected_op == "ask":
            assert "600519.SH" in out["data"]["final_result"] and "贵州茅台" in out["data"]["final_result"]
            assert out["conversation_id"].startswith("conv_")

    # Negative fail-closed assertions: without --demo, missing API key MUST fail and never fall back to demo data
    for argv in (
        ["balance"],
        ["list-catalog", "--keyword", "收盘价"],
        ["extract-data", "--query", "昨日涨幅超过5%的股票"],
        ["query-data", "--ids", "30c51cfd8cc2fe09", "--start", "2026-12-10", "--end", "2026-12-11"],
        ["ask", "--query", "快速体检贵州茅台近期估值与财报"],
    ):
        code, out = cli.run_cli(argv, opener=forbid_network)
        assert code == 1, (argv, out)
        assert out.get("ok") is False
        assert "demo" not in out
        assert "沙盒演示数据" not in json.dumps(out, ensure_ascii=False)


def test_cli_unit_note_no_numeric_guessing_and_explicit_unit_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    # a) Death contract: 0.9868 (+0.9868%, Baosteel 600019.SH) WITHOUT explicit unit metadata -> MUST return None
    baosteel_no_unit = {
        "task_id": "ext_cli_baosteel",
        "extract_id": "ext_cli_baosteel",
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
    assert cli.detect_decimal_ratio_unit_note(baosteel_no_unit) is None
    assert cli.detect_decimal_ratio_unit_note({
        "columns": ["code", "name", "pct_chg"],
        "rows": [["600019.SH", "宝钢股份", 0.9868]],
    }) is None

    # b) Explicit percent metadata across common nesting levels
    for payload_pct in (
        {**baosteel_no_unit, "unit": "%"},
        {**baosteel_no_unit, "meta": {"unit": "percent"}},
        {"column_units": {"涨跌幅": "pct"}, "groups": baosteel_no_unit["groups"]},
        {"data": {"unit_map": {"涨跌幅": "百分数"}}, "groups": baosteel_no_unit["groups"]},
        {"columns": [{"name": "涨跌幅", "unit": "%"}], "rows": [{"涨跌幅": 0.9868}]},
        {"rows": [{"name": "涨跌幅", "value": 0.9868, "unit": "%"}]},
    ):
        note_pct = cli.detect_decimal_ratio_unit_note(payload_pct)
        assert note_pct is not None, payload_pct
        assert "数值口径提示" in note_pct
        assert "百分数" in note_pct
        assert "0.9868 即 +0.9868%" in note_pct
        assert "勿再乘 100" in note_pct
        assert "纯小数" not in note_pct

    # b2) Wide-table row with stock name + ratio col + row-level unit must NOT treat stock name as column name
    wide_dict_note = cli.detect_decimal_ratio_unit_note({
        "groups": [{"results": [{"code": "600019.SH", "name": "宝钢股份", "涨跌幅": 0.9868, "unit": "%"}]}]
    })
    assert wide_dict_note is not None and "涨跌幅" in wide_dict_note and "宝钢股份 列" not in wide_dict_note
    wide_list_note = cli.detect_decimal_ratio_unit_note({
        "columns": ["code", "name", "涨跌幅", "unit"],
        "rows": [["600019.SH", "宝钢股份", 0.9868, "%"]],
    })
    assert wide_list_note is not None and "涨跌幅" in wide_list_note and "宝钢股份 列" not in wide_list_note

    # c) Explicit decimal / ratio metadata
    for payload_dec in (
        {**baosteel_no_unit, "unit": "decimal"},
        {"meta": {"unit": "ratio"}, "groups": baosteel_no_unit["groups"]},
        {"unit_map": {"涨跌幅": "DECIMAL"}, "groups": baosteel_no_unit["groups"]},
        {"rows": [{"name": "涨跌幅", "value": 0.1, "unit": "decimal"}]},
    ):
        note_dec = cli.detect_decimal_ratio_unit_note(payload_dec)
        assert note_dec is not None, payload_dec
        assert "数值口径提示" in note_dec
        assert "纯小数" in note_dec
        assert "0.1 = 10%" in note_dec

    # End-to-end CLI extract-data & query-data verification
    responses = iter([
        FakeResponse({"code": 0, "data": baosteel_no_unit}),
        FakeResponse({"code": 0, "data": {**baosteel_no_unit, "column_units": {"涨跌幅": "%"}}}),
        FakeResponse({
            "statusCode": 200,
            "data": {
                "columns": ["code", "name", "date", "value"],
                "rows": [{"code": "600019.SH", "name": "涨跌幅", "date": "2026-12-11", "value": 0.9868}],
                "quota_charged": 1,
            },
        }),
        FakeResponse({
            "statusCode": 200,
            "data": {
                "columns": ["code", "name", "date", "value", "unit"],
                "rows": [["600019.SH", "涨跌幅", "2026-12-11", 0.9868, "percent"]],
                "quota_charged": 1,
            },
        }),
    ])

    def fake_opener(req, timeout=None):
        return next(responses)

    c1, o1 = cli.run_cli(["extract-data", "--query", "宝钢股份 2026-12-11 涨跌幅"], opener=fake_opener)
    assert c1 == 0
    assert "unit_note" not in o1
    for forbidden in ("纯小数", "0.1 = 10%", "乘 100"):
        assert forbidden not in o1["status_summary"]
    assert o1["data"]["groups"][0]["results"][0]["涨跌幅"] == 0.9868

    c2, o2 = cli.run_cli(["extract-data", "--query", "宝钢股份 2026-12-11 涨跌幅"], opener=fake_opener)
    assert c2 == 0
    assert "unit_note" in o2
    assert "0.9868 即 +0.9868%" in o2["unit_note"]
    assert "勿再乘 100" in o2["unit_note"]
    assert "纯小数" not in o2["status_summary"]

    c3, o3 = cli.run_cli(
        ["query-data", "--ids", "pct_chg_id", "--start", "2026-12-11", "--end", "2026-12-11", "--codes", "600019.SH"],
        opener=fake_opener,
    )
    assert c3 == 0
    assert "unit_note" not in o3
    for forbidden in ("纯小数", "0.1 = 10%", "乘 100"):
        assert forbidden not in o3["status_summary"]

    c4, o4 = cli.run_cli(
        ["query-data", "--ids", "pct_chg_id", "--start", "2026-12-11", "--end", "2026-12-11", "--codes", "600019.SH"],
        opener=fake_opener,
    )
    assert c4 == 0
    assert "unit_note" in o4
    assert "0.9868 即 +0.9868%" in o4["unit_note"]
    assert "勿再乘 100" in o4["status_summary"]


def test_cli_daily_close_1500_status_summary_and_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    # Direct helper checks
    assert cli.extract_actual_date_label({"actual_date": "2026-12-11", "period_type": "SINGLE_PERIOD"}) == "数据日期：2026-12-11（15:00 收盘）"
    assert cli.extract_actual_date_label({"data": {"trade_date": "2026-12-11", "meta": {"as_of_close": True}}}) == "数据日期：2026-12-11（15:00 收盘）"
    assert cli.extract_actual_date_label({"groups": [{"trade_date": "2026-12-11", "period_type": "SINGLE_PERIOD"}]}) == "数据日期：2026-12-11（15:00 收盘）"
    assert cli.extract_actual_date_label({"actual_date": "2026-12-11", "data_time_label": "15:00 收盘"}) == "数据日期：2026-12-11（15:00 收盘）"
    assert cli.extract_actual_date_label({"actual_date": "2026-12-11", "data_time_label": "（15:00 收盘）"}) == "数据日期：2026-12-11（15:00 收盘）"
    assert cli.extract_actual_date_label({"actual_date": "2026-12-11", "meta": {"data_time_label": "14:30 盘中"}}) == "数据日期：2026-12-11（14:30 盘中）"
    assert cli.extract_actual_date_label({"actual_date": "2026-12-11", "as_of_close": False}) == "数据日期：2026-12-11"
    assert (
        cli.extract_actual_date_label({"actual_date": "2026-12-14", "period_type": "SINGLE_PERIOD", "as_of_close": False})
        == "数据日期：2026-12-14"
    )
    assert (
        cli.extract_actual_date_label({"actual_date": "2026-12-14", "period_type": "SINGLE_PERIOD", "meta": {"as_of_close": "false"}})
        == "数据日期：2026-12-14"
    )
    assert cli.extract_actual_date_label({"start_time": "2026-12-08", "end_time": "2026-12-11", "period_type": "SINGLE_PERIOD"}) == "数据区间：2026-12-08 ~ 2026-12-11"

    # Dedup checks
    already_cn = "完整完成：返回 1 组共 1 行，数据日期：2026-12-11（15:00 收盘）。"
    assert cli.append_actual_date_to_summary(already_cn, {"actual_date": "2026-12-11", "period_type": "SINGLE_PERIOD"}) == already_cn
    already_ascii = "完整完成：返回 1 组共 1 行，数据日期：2026-12-11(15:00 收盘)。"
    assert cli.append_actual_date_to_summary(already_ascii, {"actual_date": "2026-12-11", "as_of_close": True}) == already_ascii
    bare_existing = "完整完成：返回 1 组共 1 行，数据日期：2026-12-11。"
    upgraded = cli.append_actual_date_to_summary(bare_existing, {"actual_date": "2026-12-11", "period_type": "SINGLE_PERIOD"})
    assert upgraded == "完整完成：返回 1 组共 1 行，数据日期：2026-12-11（15:00 收盘）。"
    assert cli.append_actual_date_to_summary(upgraded, {"actual_date": "2026-12-11", "period_type": "SINGLE_PERIOD"}) == upgraded

    responses = iter([
        FakeResponse({
            "code": 0,
            "data": {
                "task_id": "ext_cli_close",
                "extract_id": "ext_cli_close",
                "actual_date": "2026-12-11",
                "period_type": "SINGLE_PERIOD",
                "groups": [{"results": [{"code": "600019.SH", "name": "宝钢股份", "涨跌幅": 0.9868}]}],
                "meta": {"quota_charged": 1},
            },
        }),
        FakeResponse({
            "statusCode": 200,
            "data": {
                "as_of_close": True,
                "columns": ["code", "date", "value"],
                "rows": [{"code": "600019.SH", "date": "2026-12-11", "value": 7.12}],
                "quota_charged": 1,
            },
        }),
        FakeResponse({
            "code": 0,
            "data": {
                "actual_date": "2026-12-11",
                "data_time_label": "15:00 收盘",
                "rows": [{"code": "600019.SH", "value": 7.12}],
                "total_rows": 1,
            },
        }),
    ])

    def fake_opener(req, timeout=None):
        return next(responses)

    c1, o1 = cli.run_cli(["extract-data", "--query", "宝钢股份 2026-12-11 收盘涨跌幅"], opener=fake_opener)
    assert c1 == 0
    assert "数据日期：2026-12-11（15:00 收盘）" in o1["status_summary"]
    assert o1["status_summary"].count("15:00 收盘") == 1

    c2, o2 = cli.run_cli(
        ["query-data", "--ids", "30c51cfd8cc2fe09", "--start", "2026-12-11", "--end", "2026-12-11", "--codes", "600019.SH"],
        opener=fake_opener,
    )
    assert c2 == 0
    assert "数据日期：2026-12-11（15:00 收盘）" in o2["status_summary"]

    c3, o3 = cli.run_cli(["get-extract-detail", "--task-id", "ext_cli_close"], opener=fake_opener)
    assert c3 == 0
    assert "数据日期：2026-12-11（15:00 收盘）" in o3["status_summary"]


def test_cli_unit_note_summary_no_double_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    pct_note = cli.detect_decimal_ratio_unit_note({"columns": [{"name": "涨跌幅", "unit": "%"}]})
    assert pct_note is not None and pct_note.endswith("。") and "。。" not in pct_note

    dec_note = cli.detect_decimal_ratio_unit_note({"columns": [{"name": "涨跌幅", "unit": "decimal"}]})
    assert dec_note is not None and dec_note.endswith("。") and "。。" not in dec_note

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
            s = cli._summarize_query_data(payload, {"total_quota": 1}, unit_note=note)
            assert s.endswith("。"), s
            assert "。。" not in s, s
            if note in ("。", "   ", None):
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
            s = cli._summarize_extract_data(payload, {"total_quota": 1}, unit_note=note)
            assert s.endswith("。"), s
            assert "。。" not in s, s
            if note in ("。", "   ", None):
                assert "；。" not in s, s

    responses = iter([
        FakeResponse({
            "code": 0,
            "data": {
                "task_id": "ext_cli_u1",
                "extract_id": "ext_cli_u1",
                "actual_date": "2026-12-11",
                "period_type": "SINGLE_PERIOD",
                "column_units": {"涨跌幅": "%"},
                "groups": [{"results": [{"code": "600019.SH", "name": "宝钢股份", "涨跌幅": 0.9868}]}],
                "meta": {"quota_charged": 1},
            },
        }),
        FakeResponse({
            "statusCode": 200,
            "data": {
                "as_of_close": True,
                "columns": [{"name": "涨跌幅", "unit": "decimal"}],
                "rows": [{"code": "600019.SH", "date": "2026-12-11", "涨跌幅": 0.05}],
                "quota_charged": 1,
            },
        }),
    ])

    def fake_opener(req, timeout=None):
        return next(responses)

    c1, o1 = cli.run_cli(["extract-data", "--query", "宝钢股份 2026-12-11 涨跌幅"], opener=fake_opener)
    assert c1 == 0
    assert o1["unit_note"].endswith("。") and "。。" not in o1["unit_note"]
    assert o1["status_summary"].endswith("。")
    assert "。。" not in o1["status_summary"]
    assert "数值口径提示：" in o1["status_summary"]

    c2, o2 = cli.run_cli(
        ["query-data", "--ids", "pct_chg_id", "--start", "2026-12-11", "--end", "2026-12-11", "--codes", "600019.SH"],
        opener=fake_opener,
    )
    assert c2 == 0
    assert o2["unit_note"].endswith("。") and "。。" not in o2["unit_note"]
    assert o2["status_summary"].endswith("。")
    assert "。。" not in o2["status_summary"]
    assert "数值口径提示：" in o2["status_summary"]


def test_cli_export_extract_csv_streaming_preview_and_security(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    monkeypatch.chdir(tmp_path)

    header = "code,name,close\r\n"
    body = "".join(f"0000{i:02d}.SZ,样例{i},{20.0 + i:.2f}\r\n" for i in range(45))
    csv_bytes = ("\ufeff" + header + body).encode("utf-8")

    calls: list[str] = []

    class _FakeBytesResp:
        def __init__(self, raw: bytes) -> None:
            self._buf = io.BytesIO(raw)
            self.headers = {"Content-Type": "text/csv; charset=utf-8"}

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_opener(req, timeout=None):
        calls.append(req.full_url)
        return _FakeBytesResp(csv_bytes)

    # 路径穿越与非 .csv 扩展名在发起任何 HTTP 请求前即被拦截
    c_bad1, o_bad1 = cli.run_cli(
        ["export-extract-csv", "--task-id", "ext_cli_45", "--output", "../escape.csv"],
        opener=fake_opener,
    )
    assert c_bad1 != 0 and o_bad1["ok"] is False
    c_bad2, o_bad2 = cli.run_cli(
        ["export-extract-csv", "--task-id", "ext_cli_45", "--output", "out.txt"],
        opener=fake_opener,
    )
    assert c_bad2 != 0 and o_bad2["ok"] is False
    assert calls == []

    # 正常流式导出：落盘全量 45 行，响应仅预览前 20 行
    c_ok, o_ok = cli.run_cli(
        ["export-extract-csv", "--task-id", "ext_cli_45", "--output", "out/data.csv"],
        opener=fake_opener,
    )
    assert c_ok == 0 and o_ok["ok"] is True
    assert o_ok["operation"] == "export-extract-csv"
    assert o_ok["task_id"] == "ext_cli_45"
    assert o_ok["quota_cost"] == 0
    assert o_ok["total_rows"] == 45
    assert o_ok["columns"] == ["code", "name", "close"]
    assert len(o_ok["preview_rows"]) == 20
    assert o_ok["truncated"] is True
    assert o_ok["preview_rows"][0]["code"] == "000000.SZ"
    saved = Path(o_ok["saved_path"])
    assert saved.exists() and saved.read_bytes() == csv_bytes
    assert len(calls) == 1
    assert "/zhiqiaoAgent/api/task/ext_cli_45/extract_detail/export?format=csv" in calls[0]


def test_cli_extract_data_surfaces_quota_cost_storage_tier_and_export_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    resp = FakeResponse({
        "code": 0,
        "message": "ok",
        "data": {
            "task_id": "ext_cli_tier_1",
            "extract_id": "ext_cli_tier_1",
            "quota_cost": 4,
            "storage_tier": "oss_csv",
            "export_url": "/zhiqiaoAgent/api/task/ext_cli_tier_1/extract_detail/export?format=csv",
            "groups": [{"results": [{"code": "600519.SH", "name": "贵州茅台"}]}],
            "meta": {"quota_cost": 4},
        },
    })

    code, out = cli.run_cli(
        ["extract-data", "--query", "贵州茅台近20日指标"],
        opener=lambda req, timeout=None: resp,
    )
    assert code == 0 and out["ok"] is True
    assert out["quota_cost"] == 4
    assert out["storage_tier"] == "oss_csv"
    assert out["export_url"] == "/zhiqiaoAgent/api/task/ext_cli_tier_1/extract_detail/export?format=csv"
    assert out["billing_summary"]["total_quota"] == 4


def test_cli_update_check_same_version_newer_ttl_disable_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.reset_update_notice_state()
    monkeypatch.delenv("ZHIQIAO_DISABLE_UPDATE_CHECK", raising=False)

    # 1) Same version -> silent
    c_same = tmp_path / "same.json"
    assert (
        cli.check_for_update(
            current_version="0.2.0",
            cache_path=c_same,
            now_fn=lambda: 1000.0,
            opener=lambda req, timeout=None: FakeResponse(raw_bytes=b"Kit-Version: 0.2.0\n"),
            env={},
        )
        is None
    )

    # 2) Remote newer via main(--demo) -> stdout stays pure JSON, stderr gets 1 notice line, 2nd call silent
    c_new = tmp_path / "new.json"
    net_calls = 0

    def fake_opener(req, timeout=None):
        nonlocal net_calls
        net_calls += 1
        return FakeResponse(raw_bytes=b"# Zhiqiao\nKit-Version: 0.2.4\n")

    monkeypatch.setattr(cli, "default_update_cache_path", lambda: c_new)
    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_opener)

    try:
        rc1 = cli.main(["extract-data", "--query", "昨日涨幅超过5%的股票", "--demo"])
        cap1 = capsys.readouterr()
        assert rc1 == 0
        parsed1 = json.loads(cap1.out)
        assert parsed1["ok"] is True
        assert "_update_notice" not in parsed1
        assert "v0.2.4" in cap1.err
        assert "zhiqiao-skills.zip" in cap1.err
        assert len(cap1.err.strip().splitlines()) == 1
        assert net_calls == 1

        # Second invocation in same process: TTL cache hit (0 network) + anti-spam (empty stderr)
        rc2 = cli.main(["extract-data", "--query", "昨日涨幅超过5%的股票", "--demo"])
        cap2 = capsys.readouterr()
        assert rc2 == 0
        assert json.loads(cap2.out)["ok"] is True
        assert cap2.err == ""
        assert net_calls == 1
    finally:
        cli.reset_update_notice_state()

    # 3) ZHIQIAO_DISABLE_UPDATE_CHECK=1 -> skips check, 0 network calls
    c_dis = tmp_path / "dis.json"
    dis_calls = 0

    def dis_opener(req, timeout=None):
        nonlocal dis_calls
        dis_calls += 1
        return FakeResponse(raw_bytes=b"Kit-Version: 9.9.9\n")

    assert (
        cli.check_for_update(
            current_version="0.2.0",
            cache_path=c_dis,
            opener=dis_opener,
            env={"ZHIQIAO_DISABLE_UPDATE_CHECK": "1"},
        )
        is None
    )
    assert dis_calls == 0

    # 4) Timeout + unwritable cache dir -> 0 crashes
    blocker = tmp_path / "blocker_file"
    blocker.write_text("x", encoding="utf-8")
    assert (
        cli.check_for_update(
            current_version="0.2.0",
            cache_path=blocker / "update_check.json",
            opener=lambda req, timeout=None: (_ for _ in ()).throw(TimeoutError("timeout")),
            env={},
        )
        is None
    )


def test_cli_status_query_billing_summary_history_and_balance_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    # 1) Direct helper contract
    icir_data = {
        "task_id": "icir_cli_hist_1",
        "status": "done",
        "summary": {"ic_mean": 0.04, "ir": 0.65, "ic_positive_prob": 0.6, "long_short_return": 0.12},
    }
    rep_data = {"task_id": "rep_cli_hist_1", "report_id": "rpt_cli_hist_1", "status": "completed"}

    for cost in (5, 0, None):
        icir_st = cli._summarize_factor_icir(
            icir_data,
            {"total_quota": cost, "balance_after": 95},
            is_status_query=True,
        )
        assert "本次查询扣 0" in icir_st and "当时余额 95" in icir_st
        assert "本次扣" not in icir_st and "扣后余额" not in icir_st
        if cost is None:
            assert "历史结算" not in icir_st
        else:
            assert f"该任务历史结算 {cost} 算力（本次查询扣 0）" in icir_st

        icir_live = cli._summarize_factor_icir(
            icir_data,
            {"total_quota": cost, "balance_after": 95},
        )
        assert "扣后余额 95" in icir_live
        assert "历史结算" not in icir_live and "当时余额" not in icir_live
        if cost is not None:
            assert f"本次扣 {cost} 算力" in icir_live

    for cost in (7, 0, None):
        rep_st = cli._summarize_report(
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

        rep_live = cli._summarize_report(
            rep_data,
            {"total_quota": cost, "balance_after": 93},
        )
        assert "扣后余额 93" in rep_live
        assert "历史结算" not in rep_live and "当时余额" not in rep_live
        if cost is not None:
            assert f"本次扣 {cost} 算力" in rep_live

    # 2) End-to-end CLI subcommand paths
    icir_done_payload = {
        "task_id": "icir_cli_e2e_1",
        "status": "done",
        "summary": {"ic_mean": 0.05, "ir": 0.8, "ic_positive_prob": 0.62, "long_short_return": 0.15},
        "quota_consumed": {"amount": 5, "balance_after": 95},
    }
    agent_done_payload = {
        "task_id": "tsk_cli_e2e_1",
        "report_id": "rep_cli_e2e_1",
        "status": "completed",
        "final_result": "# 投研分析\n完成",
        "quota_consumed": {"amount": 7, "balance_after": 93},
    }

    def fake_opener(req, timeout=None):
        url = req.full_url
        if "/quant/calIcr/progress/" in url:
            return FakeResponse({"statusCode": 200, "data": icir_done_payload})
        if "/quant/calIcr/" in url:
            return FakeResponse({"statusCode": 200, "data": icir_done_payload})
        if "/zhiqiaoAgent/api/task/create" in url:
            return FakeResponse({"task_id": "tsk_cli_e2e_1", "status": "pending"})
        if "/zhiqiaoAgent/api/task/tsk_cli_e2e_1/status" in url:
            return FakeResponse(agent_done_payload)
        raise AssertionError(f"unexpected cli request: {url}")

    c_p, o_p = cli.run_cli(["factor-icir-progress", "--task-id", "icir_cli_e2e_1"], opener=fake_opener)
    assert c_p == 0 and o_p["ok"] is True
    assert "该任务历史结算 5 算力（本次查询扣 0）" in o_p["status_summary"]
    assert "当时余额 95" in o_p["status_summary"]
    assert "本次扣 5" not in o_p["status_summary"] and "扣后余额" not in o_p["status_summary"]

    c_r, o_r = cli.run_cli(
        ["factor-icir", "--factor-id6", "93ef8d17f897e561", "--start-date", "2025-01-01", "--end-date", "2025-06-30"],
        opener=fake_opener,
    )
    assert c_r == 0 and o_r["ok"] is True
    assert "本次扣 5 算力" in o_r["status_summary"] and "扣后余额 95" in o_r["status_summary"]
    assert "历史结算" not in o_r["status_summary"] and "当时余额" not in o_r["status_summary"]

    c_s, o_s = cli.run_cli(["agent-status", "--task-id", "tsk_cli_e2e_1"], opener=fake_opener)
    assert c_s == 0 and o_s["ok"] is True
    assert "该任务历史结算 7 算力（本次查询扣 0）" in o_s["status_summary"]
    assert "当时余额 93" in o_s["status_summary"]
    assert "本次扣 7" not in o_s["status_summary"] and "扣后余额" not in o_s["status_summary"]

    c_a, o_a = cli.run_cli(["ask", "--query", "分析白酒"], opener=fake_opener, sleep_fn=lambda _s: None)
    assert c_a == 0 and o_a["ok"] is True
    assert "本次扣 7 算力" in o_a["status_summary"] and "扣后余额 93" in o_a["status_summary"]
    assert "历史结算" not in o_a["status_summary"] and "当时余额" not in o_a["status_summary"]


def test_cli_agent_picks_projection_nested_fallback_and_non_terminal_quota_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)

    # Top-level projection preserves +/-/0 change_pct and strips internal keys/containers
    raw_top = {
        "task_id": "tsk_cli_pick",
        "status": "completed",
        "id701": "  701_cli_top  ",
        "picks": [
            {"code": "000001.SZ", "name": "平安银行", "change_pct": 9.98, "rank": 1, "secret": "drop"},
            {"code": "600519.SH", "name": "贵州茅台", "change_pct": -2.35, "rank": 2},
            {"code": "300750.SZ", "name": "宁德时代", "change_pct": 0.0, "rank": 3},
        ],
        "steps": [{"raw": "drop"}],
    }
    proj = cli.project_agent_task_payload(raw_top, is_terminal_success=True)
    assert proj["id701"] == "701_cli_top" and proj["pick_count"] == 3 and "steps" not in proj
    assert [p["change_pct"] for p in proj["picks"]] == [9.98, -2.35, 0.0]

    # Non-terminal vs terminal amount==0 summary wording
    assert "zero_quota_early_exit" not in cli.build_execution_summary({"status": "running", "quota_consumed": {"amount": 0}})
    assert cli.build_execution_summary({"status": "poll_error", "quota_consumed": {"amount": 0}})["quota_note"] == "状态查询中断，请稍后重试确认结算。"
    assert cli.build_execution_summary({"status": "timeout", "quota_consumed": {"amount": 0}})["quota_note"] == "轮询超时，状态未确认，请稍后查询确认结算。"
    assert cli.build_execution_summary({"status": "completed", "quota_consumed": {"amount": 0}})["zero_quota_early_exit"] is True

    # Nested execution_results fallback + E2E CLI agent-status
    nested_detail = {
        "task_id": "tsk_cli_nested",
        "status": "completed",
        "final_result": "# 选股完成",
        "execution_results": [
            {
                "api_results": [
                    {
                        "success": True,
                        "skill_name": "smartstock-screen",
                        "data": {
                            "id701": "701_cli_nested",
                            "pick_count": 1,
                            "picks": [{"code": "600519.SH", "name": "贵州茅台", "change_pct": 2.34, "rank": 1, "internal": True}],
                        },
                    }
                ]
            }
        ],
        "quota_consumed": {"amount": 1},
    }

    def opener(req, timeout=None):
        if "/task/tsk_cli_run/status" in req.full_url:
            return FakeResponse({"task_id": "tsk_cli_run", "status": "running", "quota_consumed": {"amount": 0}})
        if "/task/tsk_cli_nested/status" in req.full_url:
            return FakeResponse(nested_detail)
        raise AssertionError(req.full_url)

    c_run, o_run = cli.run_cli(["agent-status", "--task-id", "tsk_cli_run"], opener=opener)
    assert c_run == 0 and "zero_quota_early_exit" not in o_run["execution_summary"]
    assert o_run["execution_summary"]["quota_note"] == "执行中，完成后按实际结算。"

    c_done, o_done = cli.run_cli(["agent-status", "--task-id", "tsk_cli_nested"], opener=opener)
    assert c_done == 0 and o_done["data"]["id701"] == "701_cli_nested" and o_done["data"]["pick_count"] == 1
    assert o_done["data"]["picks"] == [{"code": "600519.SH", "name": "贵州茅台", "change_pct": 2.34, "rank": 1}]
    assert "execution_results" not in o_done["data"]
    assert o_done["execution_summary"]["id701"] == "701_cli_nested" and o_done["execution_summary"]["pick_count"] == 1


def test_cli_summarize_report_clarify_and_missing_report_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CLI 端与 MCP 1:1 对齐：澄清追问或无 report_id 时绝不误报『AI 投研分析报告已生成』。"""
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY)
    monkeypatch.setenv("ZHIQIAO_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setattr(cli, "_read_env_float", lambda *_a, **_kw: 0.0 if "INTERVAL" in _a[0] else 2.0)

    cases = [
        (
            {"task_id": "t_c1", "status": "completed", "planner_output": {"clarify": {"question": "请问查哪只股票？"}}},
            "需补充信息：需要进一步澄清，尚未生成完整报告",
            True,
        ),
        (
            {"task_id": "t_c2", "status": "completed", "clarify": {"question": "请明确时间范围"}},
            "需补充信息：需要进一步澄清，尚未生成完整报告",
            True,
        ),
        (
            {
                "task_id": "t_c3",
                "status": "completed",
                "context_history": [{"role": "planner", "type": "clarify", "message": "请选择标的"}],
            },
            "需补充信息：需要进一步澄清，尚未生成完整报告",
            True,
        ),
        (
            {"task_id": "t_c4", "status": "clarify", "report_id": "stale_r"},
            "需补充信息：需要进一步澄清，尚未生成完整报告",
            True,
        ),
        (
            {"task_id": "t_n1", "status": "completed", "saved_to_report": None},
            "任务已返回答复，未保存报告文件",
            True,
        ),
        (
            {"task_id": "t_b1", "status": "completed", "saved_to_report": False},
            "仅气泡答复，无报告文件",
            True,
        ),
        (
            {"task_id": "t_s1", "status": "completed", "report_id": "r1", "saved_to_report": True},
            "AI 投研分析报告已保存",
            False,
        ),
        (
            {"task_id": "t_l1", "status": "completed", "report_id": "r_legacy", "saved_to_report": None},
            "AI 投研分析报告已生成",
            False,
        ),
    ]
    for payload, expected, forbid_generated in cases:
        summary = cli._summarize_report(payload, {})
        assert expected in summary, summary
        if forbid_generated:
            assert "AI 投研分析报告已生成" not in summary, summary

    def opener(req, timeout=None):
        url = req.full_url
        if "/zhiqiaoAgent/api/task/create" in url:
            return FakeResponse({"task_id": "tsk_cli_clarify", "status": "queued"})
        if "/zhiqiaoAgent/api/task/tsk_cli_clarify/status" in url:
            return FakeResponse(
                {
                    "task_id": "tsk_cli_clarify",
                    "status": "completed",
                    "final_result": "请问您想查询哪只股票？",
                    "planner_output": {"clarify": {"question": "请问您想查询哪只股票？"}},
                }
            )
        if "/zhiqiaoAgent/api/reports" in url:
            return FakeResponse({"data": []})
        raise AssertionError(url)

    code, out = cli.run_cli(["ask", "--query", "看看它的估值", "--confirm"], opener=opener)
    assert code == 0
    assert "需要进一步澄清，尚未生成完整报告" in out["status_summary"]
    assert "AI 投研分析报告已生成" not in out["status_summary"]

    exp_code, exp_out = cli.run_cli(
        [
            "ask",
            "--query",
            "看看它的估值",
            "--export-format",
            "markdown",
            "--output",
            str(tmp_path / "clarify.md"),
            "--confirm",
        ],
        opener=opener,
    )
    assert exp_code != 0 and exp_out.get("code") == "NEEDS_CLARIFICATION"
