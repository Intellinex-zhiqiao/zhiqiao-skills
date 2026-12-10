#!/usr/bin/env python3
"""智桥公网开放 API 零第三方依赖直调脚本（仅使用 Python 3 标准库）。

支持 6 个已上线公网接口：
  - list-catalog       (免费) GET  /quant/data/catalog/
  - list-strategies    (免费) POST /quant/listStrategiesBySession/
  - query-data         (收费) POST /quant/data/query/
  - extract-data       (收费) POST /zhiqiaoAgent/api/data/extract
  - get-extract-detail (免费) GET  /zhiqiaoAgent/api/task/{task_id}/extract_detail
  - generate-report    (收费) POST /zhiqiaoAgent/api/task/create + 轮询 /status

安全约束：
  - API Key 仅从 ZHIQIAO_API_KEY（兼容 ZHIQIAO_OPEN_API_KEY）环境变量读取，禁止 CLI 传入。
  - 收费命令默认拒绝执行，输出确认参数与计费说明，仅在显式传 --confirm 后发起请求。
  - 所有错误与日志均自动脱敏，严禁回显 sk-... 明文。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Mapping

DEFAULT_BASE_URL = "https://api.zhiqiaocaijing.com"
DEFAULT_AUTH_SCHEME = "x-api-key"
DEFAULT_TIMEOUT_SECONDS = 60.0
EXTRACT_DEFAULT_TIMEOUT_SECONDS = 70.0
DEFAULT_POLL_INTERVAL_SECONDS = 1.0
DEFAULT_POLL_TIMEOUT_SECONDS = 300.0

TERMINAL_SUCCESS_STATES = {"succeeded", "completed", "partial"}
TERMINAL_FAILURE_STATES = {"failed", "cancelled", "expired"}
VALID_AUTH_SCHEMES = {"x-api-key", "bearer"}
LOCAL_HTTP_HOSTS = {"localhost", "127.0.0.1", "::1"}
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{4,}\b")
_API_KEY_ARG_RE = re.compile(r"(--api[-_]?key(?:=|\s+))(\S+)", re.IGNORECASE)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止跟随任何 HTTP 3xx 重定向，防止 X-Api-Key / Authorization 跨 host 或降级泄漏。"""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler).open


class _SafeArgumentParser(argparse.ArgumentParser):
    """CLI 解析报错自动脱敏，严禁回显 --api-key 值或 sk- 凭据。"""

    def error(self, message: str) -> Any:
        safe = _API_KEY_ARG_RE.sub(r"\1[REDACTED]", redact_secrets(message))
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {safe}\n")


def configure_utf8_stdio() -> None:
    """Windows UTF-8 护栏：避免 GBK 终端输出中文 JSON 报错或乱码。"""
    for stream in (sys.stdout, sys.stderr):
        reconfig = getattr(stream, "reconfigure", None)
        if callable(reconfig):
            try:
                reconfig(encoding="utf-8", errors="replace")
            except Exception:
                pass


def redact_secrets(text: str, api_key: str | None = None) -> str:
    cleaned = str(text)
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    return _SK_TOKEN_RE.sub("[REDACTED]", cleaned)


class CliError(RuntimeError):
    def __init__(self, category: str, code: str, message: str, *, status_code: int | None = None,
                 request_id: str | None = None, retry_after: int | None = None, quota_code: int | None = None) -> None:
        self.category, self.code, self.message = category, code, message
        self.status_code, self.request_id, self.retry_after, self.quota_code = status_code, request_id, retry_after, quota_code
        super().__init__(message)

    def to_dict(self, api_key: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "category": self.category, "code": redact_secrets(self.code, api_key), "message": redact_secrets(self.message, api_key)}
        for field, val in (("status_code", self.status_code), ("request_id", self.request_id), ("retry_after", self.retry_after), ("quota_code", self.quota_code)):
            if val is not None and val != "":
                out[field] = val
        return out


def _read_env_float(primary: str, fallback: str, default: float) -> float:
    raw = os.getenv(primary) or os.getenv(fallback)
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def resolve_base_url() -> str:
    url = (os.getenv("ZHIQIAO_BASE_URL") or os.getenv("ZHIQIAO_OPEN_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if (parsed.scheme == "https" and parsed.netloc) or (parsed.scheme == "http" and (parsed.hostname or "").lower() in LOCAL_HTTP_HOSTS):
        return url
    raise CliError("config_error", "INVALID_BASE_URL", "ZHIQIAO_BASE_URL 必须使用 https://（仅 localhost / 127.0.0.1 测试允许 http://）。")


def resolve_api_key() -> str:
    key = (os.getenv("ZHIQIAO_API_KEY") or os.getenv("ZHIQIAO_OPEN_API_KEY") or "").strip()
    if not key:
        raise CliError("invalid", "API_KEY_MISSING", "未检测到环境变量 ZHIQIAO_API_KEY（或 ZHIQIAO_OPEN_API_KEY），请配置后重试。")
    if not key.startswith("sk-"):
        raise CliError("invalid", "API_KEY_FORMAT_INVALID", "API Key 格式无效：必须以 sk- 开头（请检查环境变量，切勿在命令行传明文）。")
    return key


def resolve_auth_scheme() -> str:
    scheme = (os.getenv("ZHIQIAO_AUTH_SCHEME") or DEFAULT_AUTH_SCHEME).strip().lower()
    if scheme not in VALID_AUTH_SCHEMES:
        raise CliError("config_error", "INVALID_AUTH_SCHEME", f"ZHIQIAO_AUTH_SCHEME 仅支持 {sorted(VALID_AUTH_SCHEMES)}。")
    return scheme


def _parse_retry_after(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        val = int(float(raw.strip()))
        return val if val >= 0 else None
    except ValueError:
        return None


def _format_validation_detail(items: list[Any], *, max_len: int = 300) -> str:
    parts: list[str] = []
    for item in items[:6]:
        if isinstance(item, Mapping):
            loc = item.get("loc")
            loc_str = ".".join(str(p) for p in loc) if isinstance(loc, (list, tuple)) else str(loc or "")
            msg = str(item.get("msg") or item.get("message") or "").strip()
            parts.append(f"{loc_str}: {msg}" if loc_str else msg)
        else:
            parts.append(str(item))
    joined = "; ".join(p for p in parts if p) or "request validation failed"
    return joined[:max_len]


def extract_error_fields(status_code: int, body: Any) -> tuple[str, str, int | None]:
    default_msg = f"HTTP {status_code}"
    if not isinstance(body, Mapping):
        return "HTTP_ERROR", default_msg, None

    quota_code: int | None = None
    detail = body.get("detail")
    if isinstance(detail, Mapping):
        raw_qc = detail.get("quota_code")
        if isinstance(raw_qc, int) and not isinstance(raw_qc, bool):
            quota_code = raw_qc
        code = str(detail.get("code") or detail.get("error") or "HTTP_ERROR")
        message = str(detail.get("message") or detail.get("msg") or code)
        return code, message, quota_code
    if isinstance(detail, list):
        return "VALIDATION_ERROR", _format_validation_detail(detail), None
    if isinstance(detail, str) and detail.strip():
        return detail.strip(), detail.strip(), None

    error = body.get("error")
    if isinstance(error, Mapping):
        return str(error.get("code") or "HTTP_ERROR"), str(error.get("message") or default_msg), None
    if isinstance(error, str) and error.strip():
        return error.strip(), str(body.get("message") or error.strip()), None

    data = body.get("data")
    if isinstance(data, Mapping) and data.get("error") is not None:
        data_err = data.get("error")
        if isinstance(data_err, Mapping):
            return str(data_err.get("code") or "HTTP_ERROR"), str(data_err.get("message") or default_msg), None
        code = str(data_err).strip() or "HTTP_ERROR"
        return code, str(data.get("message") or code), None

    if "code" in body or "message" in body:
        return str(body.get("code") or "HTTP_ERROR"), str(body.get("message") or default_msg), None

    return "HTTP_ERROR", default_msg, None


def classify_error(status_code: int, raw_code: str, message: str, quota_code: int | None) -> str:
    lower = raw_code.strip().lower()
    msg_clean = message.strip()
    if status_code == 402 or quota_code == 4001 or lower == "quota_insufficient":
        return "quota_insufficient"
    if status_code == 401 or lower in {"invalid", "api_key_invalid", "invalid_api_key", "missing"}:
        return "invalid"
    if status_code == 403:
        if lower == "ip_denied":
            return "ip_denied"
        if lower in {"scope_denied", "insufficient_scope"} or msg_clean.startswith("权限不足"):
            return "scope_denied"
        if lower in {"api_key_route_not_allowed", "delegated_route_not_allowed"} or "无权访问该路由" in msg_clean:
            return "route_not_allowed"
        return "forbidden"
    if status_code == 422 or lower == "validation_error":
        return "validation_error"
    if status_code == 429 or lower in {"rate_limited", "daily_quota_exceeded", "exhausted", "quota_concurrency_limited"}:
        return "rate_limited"
    if status_code == 503 or lower in {
        "api_key_verify_unavailable", "quota_service_unavailable",
        "idempotency_unavailable", "idempotency_service_unavailable", "upstream_unavailable",
    }:
        return "upstream_unavailable"
    if 300 <= status_code < 400:
        return "redirect_blocked"
    if 500 <= status_code < 600:
        return "server_error"
    return "http_error"


def _unwrap_data(payload: Mapping[str, Any]) -> dict[str, Any]:
    if "data" in payload:
        data = payload["data"]
        return dict(data) if isinstance(data, Mapping) else {"result": data}
    return dict(payload)


def _split_csv_args(values: list[str] | None) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    for raw in values:
        for part in raw.split(","):
            item = part.strip()
            if item:
                out.append(item)
    return out


def http_request(
    method: str,
    path: str,
    *,
    base_url: str,
    api_key: str,
    auth_scheme: str,
    json_body: Mapping[str, Any] | None = None,
    query_params: Mapping[str, Any] | None = None,
    idempotent: bool = False,
    idempotency_key: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    opener: Callable[..., Any] = _NO_REDIRECT_OPENER,
) -> dict[str, Any]:
    url = f"{base_url}{path}"
    if query_params:
        encoded = urllib.parse.urlencode(
            {k: ("true" if v is True else "false" if v is False else str(v)) for k, v in query_params.items()}
        )
        url = f"{url}?{encoded}"

    headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "zhiqiao-skills-cli/0.1.0",
    }
    if auth_scheme == "bearer":
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        headers["X-Api-Key"] = api_key

    if idempotent or idempotency_key:
        headers["Idempotency-Key"] = (idempotency_key or "").strip() or str(uuid.uuid4())

    data_bytes: bytes | None = None
    if json_body is not None:
        data_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
    try:
        with opener(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            if status_code == 204:
                return {}
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raw_headers = exc.headers or {}
        request_id = raw_headers.get("X-Request-Id")
        retry_after = _parse_retry_after(raw_headers.get("Retry-After"))
        try:
            body_text = exc.read().decode("utf-8", errors="replace")
            body = json.loads(body_text) if body_text else None
        except Exception:
            body = None
        code, message, quota_code = extract_error_fields(exc.code, body)
        category = classify_error(exc.code, code, message, quota_code)
        raise CliError(
            category,
            code,
            redact_secrets(message, api_key),
            status_code=exc.code,
            request_id=request_id,
            retry_after=retry_after,
            quota_code=quota_code,
        ) from None
    except (TimeoutError, socket.timeout):
        raise CliError("timeout", "REQUEST_TIMEOUT", f"请求超时（>{timeout:g}s）。") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise CliError("timeout", "REQUEST_TIMEOUT", f"请求超时（>{timeout:g}s）。") from None
        reason_name = type(exc.reason).__name__ if exc.reason is not None else "URLError"
        raise CliError("network_error", "NETWORK_ERROR", f"网络传输失败（{reason_name}）。") from None

    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except ValueError:
        raise CliError("http_error", "NON_JSON_RESPONSE", "服务端返回了非 JSON 响应。") from None
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def _confirmation_payload(
    *, operation: str, method: str, path: str, required_scopes: list[str], billing_notice: str, parameters: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "ok": False, "confirmation_required": True, "operation": operation, "method": method, "path": path,
        "required_scopes": required_scopes, "billing_notice": billing_notice, "parameters": dict(parameters),
        "hint": "此操作将消耗算力，默认拒绝执行。请向用户展示以上参数与计费说明，获得明确同意后追加 --confirm 再执行。",
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(
        prog="zhiqiao_api.py",
        description="智桥公网开放 API 零第三方依赖直调工具（API Key 仅从 ZHIQIAO_API_KEY 环境变量读取）。",
    )
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_SafeArgumentParser)

    p_cat = sub.add_parser("list-catalog", help="读取因子库一级数据大类目录（免费，需 data:factor:read）")
    p_cat.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_str = sub.add_parser("list-strategies", help="读取当前 API Key 归属用户的策略列表（免费，需 strategy:config:read）")
    p_str.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_qry = sub.add_parser("query-data", help="按指标 ID 批量查询因子库时序（收费，需 --confirm）")
    p_qry.add_argument("--ids", required=True, action="append", help="指标 ID，支持逗号分隔或重复传参（最多 10 个）")
    p_qry.add_argument("--start", required=True, help="开始日期 YYYY-MM-DD")
    p_qry.add_argument("--end", required=True, help="结束日期 YYYY-MM-DD（含首尾最多 30 天）")
    p_qry.add_argument("--codes", action="append", default=None, help="股票代码，支持逗号分隔或重复传参（最多 20 个）")
    p_qry.add_argument("--idempotency-key", default=None, help="自定义幂等键（未传则自动生成 UUID）")
    p_qry.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")
    p_qry.add_argument("--confirm", action="store_true", help="用户已明确确认扣费后传此开关")

    p_ext = sub.add_parser("extract-data", help="自然语言一步提取结构化金融数据（收费，需 --confirm）")
    p_ext.add_argument("--query", required=True, help="自然语言取数问题")
    p_ext.add_argument("--as-of-date", default=None, help="可选截止日期 YYYY-MM-DD")
    p_ext.add_argument("--max-rows", type=int, default=None, help="可选最大返回行数")
    p_ext.add_argument("--page-size", type=int, default=None, help="可选首屏预览页大小")
    p_ext.add_argument("--idempotency-key", default=None, help="自定义幂等键（未传则自动生成 UUID）")
    p_ext.add_argument("--timeout", type=float, default=EXTRACT_DEFAULT_TIMEOUT_SECONDS, help="请求超时秒数（默认 70s）")
    p_ext.add_argument("--confirm", action="store_true", help="用户已明确确认扣费后传此开关")

    p_det = sub.add_parser("get-extract-detail", help="免费分页读取 extract-data 产出的大表明细")
    p_det.add_argument("--task-id", required=True, help="extract-data 返回的 task_id")
    p_det.add_argument("--round", type=int, default=1, help="轮次（默认 1）")
    p_det.add_argument("--task-index", type=int, default=0, help="子任务序号（默认 0）")
    p_det.add_argument("--item-key", default="", help="大表 item_key")
    p_det.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    p_det.add_argument("--page-size", type=int, default=50, help="每页条数（默认 50）")
    p_det.add_argument("--include-preset", action="store_true", help="是否包含预设字段")
    p_det.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_rep = sub.add_parser("generate-report", help="创建并轮询 AI 投研分析报告任务（收费，需 --confirm）")
    p_rep.add_argument("--query", required=True, help="投研分析问题")
    p_rep.add_argument("--speed-mode", choices=["normal", "fast"], default="normal", help="生成模式（默认 normal）")
    search_grp = p_rep.add_mutually_exclusive_group()
    search_grp.add_argument("--enable-search", dest="enable_search", action="store_true", help="开启联网搜索（默认）")
    search_grp.add_argument("--no-search", dest="enable_search", action="store_false", help="关闭联网搜索")
    p_rep.set_defaults(enable_search=True)
    p_rep.add_argument("--poll-interval", type=float, default=None, help="轮询间隔秒数（默认 1s）")
    p_rep.add_argument("--timeout", type=float, default=None, help="总轮询超时秒数（默认 300s）")
    p_rep.add_argument("--no-wait", action="store_true", help="仅创建任务并立即返回 task_id，不轮询")
    p_rep.add_argument("--idempotency-key", default=None, help="自定义幂等键（未传则自动生成 UUID）")
    p_rep.add_argument("--confirm", action="store_true", help="用户已明确确认扣费后传此开关")

    return parser


def run_cli(
    argv: list[str] | None = None,
    *,
    opener: Callable[..., Any] = _NO_REDIRECT_OPENER,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> tuple[int, dict[str, Any]]:
    parser = _build_parser()
    args = parser.parse_args(argv)

    default_timeout = _read_env_float(
        "ZHIQIAO_TIMEOUT_SECONDS", "ZHIQIAO_OPEN_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS
    )

    # 收费命令先过确认门，未传 --confirm 直接返回确认 JSON，不发任何请求。
    if args.command == "query-data":
        payload: dict[str, Any] = {"ids": _split_csv_args(args.ids), "start": args.start, "end": args.end}
        codes = _split_csv_args(args.codes)
        if codes:
            payload["codes"] = codes
        if not args.confirm:
            return 2, _confirmation_payload(
                operation="query-data", method="POST", path="/quant/data/query/",
                required_scopes=["data:factor:read"], billing_notice="收费操作：按查询规模阶梯扣算力（起步 2 算力，全失败自动退还）。", parameters=payload,
            )

    elif args.command == "extract-data":
        payload = {"query": args.query}
        for field, val in (("as_of_date", args.as_of_date), ("max_rows", args.max_rows), ("page_size", args.page_size)):
            if val is not None:
                payload[field] = val
        if not args.confirm:
            return 2, _confirmation_payload(
                operation="extract-data", method="POST", path="/zhiqiaoAgent/api/data/extract",
                required_scopes=["data:factor:read", "ai:report:run"],
                billing_notice="收费操作：扣算力（全失败或超时自动释放）；大表可用 get-extract-detail 免费分页。", parameters=payload,
            )

    elif args.command == "generate-report":
        payload = {"query": args.query, "speed_mode": args.speed_mode, "enable_search": args.enable_search}
        if not args.confirm:
            return 2, _confirmation_payload(
                operation="generate-report", method="POST", path="/zhiqiaoAgent/api/task/create",
                required_scopes=["ai:report:run"], billing_notice="收费操作：创建 AI 投研分析报告任务并扣算力。", parameters=payload,
            )

    api_key: str | None = None
    active_idem_key: str | None = None
    try:
        base_url = resolve_base_url()
        auth_scheme = resolve_auth_scheme()
        api_key = resolve_api_key()

        def call(
            method: str,
            path: str,
            *,
            json_body: Mapping[str, Any] | None = None,
            query_params: Mapping[str, Any] | None = None,
            idempotent: bool = False,
            idempotency_key: str | None = None,
            timeout: float | None = None,
        ) -> dict[str, Any]:
            return http_request(
                method,
                path,
                base_url=base_url,
                api_key=api_key or "",
                auth_scheme=auth_scheme,
                json_body=json_body,
                query_params=query_params,
                idempotent=idempotent,
                idempotency_key=idempotency_key,
                timeout=timeout if timeout is not None else default_timeout,
                opener=opener,
            )

        if args.command == "list-catalog":
            return 0, {"ok": True, "operation": "list-catalog", "data": _unwrap_data(call("GET", "/quant/data/catalog/", timeout=args.timeout))}

        if args.command == "list-strategies":
            return 0, {"ok": True, "operation": "list-strategies", "data": _unwrap_data(call("POST", "/quant/listStrategiesBySession/", json_body={}, timeout=args.timeout))}

        if args.command == "query-data":
            active_idem_key = (args.idempotency_key or "").strip() or str(uuid.uuid4())
            resp = call("POST", "/quant/data/query/", json_body=payload, idempotent=True, idempotency_key=active_idem_key, timeout=args.timeout)
            return 0, {"ok": True, "operation": "query-data", "idempotency_key": active_idem_key, "data": _unwrap_data(resp)}

        if args.command == "extract-data":
            active_idem_key = (args.idempotency_key or "").strip() or str(uuid.uuid4())
            ext_timeout = args.timeout if args.timeout is not None else EXTRACT_DEFAULT_TIMEOUT_SECONDS
            resp = call("POST", "/zhiqiaoAgent/api/data/extract", json_body=payload, idempotent=True, idempotency_key=active_idem_key, timeout=ext_timeout)
            return 0, {"ok": True, "operation": "extract-data", "idempotency_key": active_idem_key, "data": _unwrap_data(resp)}

        if args.command == "get-extract-detail":
            safe_tid = urllib.parse.quote(args.task_id, safe="")
            params = {
                "round": args.round,
                "task_index": args.task_index,
                "item_key": args.item_key,
                "page": args.page,
                "page_size": args.page_size,
                "include_preset": args.include_preset,
            }
            resp = call("GET", f"/zhiqiaoAgent/api/task/{safe_tid}/extract_detail", query_params=params, timeout=args.timeout)
            return 0, {"ok": True, "operation": "get-extract-detail", "data": resp}

        if args.command == "generate-report":
            active_idem_key = (args.idempotency_key or "").strip() or str(uuid.uuid4())
            accepted = call("POST", "/zhiqiaoAgent/api/task/create", json_body=payload, idempotent=True, idempotency_key=active_idem_key)
            accepted_data = _unwrap_data(accepted)
            task_id = accepted_data.get("task_id") or accepted_data.get("job_id")
            if not isinstance(task_id, str) or not task_id:
                raise CliError("http_error", "MISSING_TASK_ID", "创建报告接口未返回 task_id。")

            if args.no_wait:
                return 0, {
                    "ok": True, "operation": "generate-report", "task_id": task_id,
                    "idempotency_key": active_idem_key, "status": str(accepted_data.get("status") or "pending"), "data": accepted_data,
                }

            poll_interval = args.poll_interval if args.poll_interval is not None else _read_env_float(
                "ZHIQIAO_JOB_POLL_INTERVAL_SECONDS", "ZHIQIAO_OPEN_JOB_POLL_INTERVAL_SECONDS", DEFAULT_POLL_INTERVAL_SECONDS
            )
            poll_timeout = args.timeout if args.timeout is not None else _read_env_float(
                "ZHIQIAO_JOB_TIMEOUT_SECONDS", "ZHIQIAO_OPEN_JOB_TIMEOUT_SECONDS", DEFAULT_POLL_TIMEOUT_SECONDS
            )
            safe_tid = urllib.parse.quote(task_id, safe="")
            status_path = f"/zhiqiaoAgent/api/task/{safe_tid}/status"
            deadline = monotonic_fn() + poll_timeout
            try:
                while monotonic_fn() < deadline:
                    job = _unwrap_data(call("GET", status_path))
                    status = str(job.get("status") or "").strip().lower()
                    if status in TERMINAL_SUCCESS_STATES:
                        return 0, {"ok": True, "operation": "generate-report", "task_id": task_id, "idempotency_key": active_idem_key, "status": status, "data": job}
                    if status in TERMINAL_FAILURE_STATES:
                        return 1, {
                            "ok": False, "operation": "generate-report", "category": "job_failed", "task_id": task_id,
                            "status": status, "message": redact_secrets(str(job.get("error_message") or f"任务以失败状态结束：{status}"), api_key), "data": job,
                        }
                    sleep_fn(poll_interval)
            except CliError as exc:
                err = exc.to_dict(api_key)
                err.update({
                    "operation": "generate-report", "task_id": task_id, "poll_path": status_path,
                    "hint": f"任务已创建（task_id={task_id}），轮询中途异常，严禁自动重发创建请求以防重复扣费；请凭 task_id 查询 {status_path}。",
                })
                return 1, err

            return 1, {
                "ok": False, "operation": "generate-report", "category": "timeout", "status": "timeout",
                "task_id": task_id, "poll_path": status_path,
                "message": "轮询任务超时；任务可能仍在服务端执行，严禁自动重发创建请求以防重复扣费。",
                "hint": f"请使用 task_id={task_id} 查询 {status_path} 获取最新进度，切勿重复执行 generate-report。",
            }

        raise CliError("config_error", "UNKNOWN_COMMAND", f"未知子命令：{args.command}")
    except CliError as exc:
        err = exc.to_dict(api_key)
        if active_idem_key:
            err["idempotency_key"] = active_idem_key
            err["hint"] = f"若需网络重试，请复用相同的 --idempotency-key {active_idem_key} 以防重复扣费。"
        return 1, err
    except Exception as exc:
        return 1, {
            "ok": False,
            "category": "unexpected_error",
            "code": type(exc).__name__,
            "message": redact_secrets(str(exc), api_key),
        }


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    code, result = run_cli(argv)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
