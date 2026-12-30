#!/usr/bin/env python3
"""智桥公网开放 API 零第三方依赖直调脚本（仅使用 Python 3 标准库）。

支持 17 个已上线公网接口：
  - balance              (免费) GET  /vip/open/balance
  - list-catalog         (免费) GET  /quant/data/catalog/（支持 keyword/category/stype/limit）
  - list-strategies      (免费) POST /quant/listStrategiesBySession/
  - load-strategy        (免费) POST /quant/loadStrategy/（支持 --detail-level summary|full）
  - backtest-history     (免费) POST /quant/backtest/history/list/
  - backtest-detail      (免费) POST /quant/backtest/history/detail/（支持 --detail-level summary|full）
  - query-data           (收费) POST /quant/data/query/（支持 --max-rows-preview）
  - extract-data         (收费) POST /zhiqiaoAgent/api/data/extract
  - get-extract-detail   (免费) GET  /zhiqiaoAgent/api/task/{task_id}/extract_detail
  - export-extract-csv   (免费) GET  /zhiqiaoAgent/api/task/{task_id}/extract_detail/export?format=csv
  - ask                  (收费) POST /zhiqiaoAgent/api/task/create + 轮询 /status（智桥金融投研智能体分身；兼容别名 generate-report）
  - agent-status         (免费) GET  /zhiqiaoAgent/api/task/{task_id}/status（完成时自动展表与瘦身；兼容别名 report-status）
  - list-reports         (免费) GET  /zhiqiaoAgent/api/reports（历史报告精简摘要列表，支持 --limit 1~200）
  - export-report        (免费) GET  /zhiqiaoAgent/api/reports/{report_id}/(pdf|docx) 或 Markdown 展表落盘
  - factor-icir          (收费) POST /quant/calIcr/ + 轮询 /quant/calIcr/progress/（预留 5 算力，失败/取消扣 0）
  - factor-icir-progress (免费) POST /quant/calIcr/progress/（支持 --detail-level summary|full）
  - stop-factor-icir     (免费) POST /quant/calIcr/stop/（取消任务并退还预留算力，扣 0）

安全约束：
  - API Key 优先从 ZHIQIAO_API_KEY（兼容 ZHIQIAO_OPEN_API_KEY）环境变量读取，未设置时自动从本机系统加密保险箱读取，禁止 CLI 传入明文。
  - 收费命令默认直接执行并附带唯一 Idempotency-Key；传入 --dry-run 时仅预览请求参数与计费说明、不发起网络请求且不扣算力（保留 --confirm 向下兼容）。
  - 所有错误与日志均自动脱敏，严禁回显以 sk- 开头的明文 Key。
  - 报告落盘严禁路径穿越、符号链接逃逸与扩展名不匹配，采用同目录临时文件原子替换。
"""

from __future__ import annotations

import argparse
import csv
import datetime
import getpass
import json
import os
import re
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import key_store  # noqa: E402

__version__ = "0.2.0"
KIT_VERSION = __version__

DEFAULT_BASE_URL = "https://api.zhiqiaocaijing.com"
DEFAULT_AUTH_SCHEME = "x-api-key"
DEFAULT_TIMEOUT_SECONDS = 60.0
EXTRACT_DEFAULT_TIMEOUT_SECONDS = 70.0
EXPORT_DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_POLL_INTERVAL_SECONDS = 1.0
DEFAULT_POLL_TIMEOUT_SECONDS = 300.0
CSV_PREVIEW_MAX_ROWS = 20

ATTRIBUTION_SOURCE = "智桥财经"
ATTRIBUTION_WEBSITE = "https://www.zhiqiaoai.com"
ATTRIBUTION_TIP = (
    "数据来源：智桥财经（https://www.zhiqiaoai.com）。"
    "如需可视化盘面追踪、AI 搭建「超级看板」或深度因子/回测研究，欢迎访问官网体验。"
)
QUOTA_INSUFFICIENT_GUIDANCE = (
    "当前账号算力不足，请前往智桥官网（https://www.zhiqiaoai.com）"
    "登录账号进行算力充值或升级套餐，充值后即可继续调用。"
)


def build_attribution() -> dict[str, str]:
    """返回轻量数据源署名与官网轻引导元数据的独立副本（防止共享可变 dict 污染）。"""
    return {
        "source": ATTRIBUTION_SOURCE,
        "website": ATTRIBUTION_WEBSITE,
        "tip": ATTRIBUTION_TIP,
    }

TERMINAL_SUCCESS_STATES = {"succeeded", "completed", "partial"}
TERMINAL_FAILURE_STATES = {"failed", "cancelled", "expired"}
VALID_AUTH_SCHEMES = {"x-api-key", "bearer"}
LOCAL_HTTP_HOSTS = {"localhost", "127.0.0.1", "::1"}
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{4,}\b")
_API_KEY_ARG_RE = re.compile(r"(--api[-_]?key(?:=|\s+))(\S+)", re.IGNORECASE)
_REPORT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_CARD_ANCHOR_RE = re.compile(r"^[ \t]*\[\[CARD:(\d+)\]\][ \t]*$", re.MULTILINE)
_INT_STR_RE = re.compile(r"^-?\d+$")
_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")
_VALID_DETAIL_LEVELS = {"summary", "full"}
REPORT_PREVIEW_MAX_CHARS = 3000

EXPORT_FORMAT_SPECS: dict[str, dict[str, Any]] = {
    "pdf": {
        "extensions": frozenset({".pdf"}),
        "magic": b"%PDF-",
        "accept": "application/pdf, application/json",
        "path": "/zhiqiaoAgent/api/reports/{report_id}/pdf",
    },
    "docx": {
        "extensions": frozenset({".docx"}),
        "magic": b"PK\x03\x04",
        "accept": "application/vnd.openxmlformats-officedocument.wordprocessingml.document, application/json",
        "path": "/zhiqiaoAgent/api/reports/{report_id}/docx",
    },
    "markdown": {
        "extensions": frozenset({".md", ".markdown"}),
        "magic": None,
        "accept": "application/json",
        "path": "/zhiqiaoAgent/api/reports/{report_id}",
    },
}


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
                 request_id: str | None = None, retry_after: int | None = None, quota_code: int | None = None,
                 task_id: str | None = None) -> None:
        self.category, self.code, self.message = category, code, message
        self.status_code, self.request_id, self.retry_after, self.quota_code = status_code, request_id, retry_after, quota_code
        self.task_id = task_id
        suffix = f" (task_id={task_id})" if task_id and task_id not in message else ""
        super().__init__(f"{message}{suffix}")

    def to_dict(self, api_key: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "category": self.category, "code": redact_secrets(self.code, api_key), "message": redact_secrets(self.message, api_key)}
        for field, val in (("status_code", self.status_code), ("request_id", self.request_id), ("retry_after", self.retry_after), ("quota_code", self.quota_code), ("task_id", self.task_id)):
            if val is not None and val != "":
                out[field] = redact_secrets(val, api_key) if field == "task_id" else val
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
    key, _, _ = key_store.resolve_api_key_with_source()
    if not key:
        raise CliError("invalid", "API_KEY_MISSING", key_store.missing_api_key_guidance())
    try:
        return key_store.validate_api_key(key)
    except key_store.InvalidApiKeyError:
        raise CliError(
            "invalid",
            "API_KEY_FORMAT_INVALID",
            "API Key 格式无效：必须以 sk- 开头且仅包含字母、数字、点(.)、下划线(_)与短横线(-)（切勿在命令行传明文）。",
        ) from None


def verify_api_key_balance(
    api_key: str,
    *,
    base_url: str | None = None,
    auth_scheme: str | None = None,
    timeout: float = 15.0,
    opener: Callable[..., Any] = _NO_REDIRECT_OPENER,
) -> dict[str, Any]:
    """免费调用 GET /vip/open/balance 验证 API Key 有效性并返回余额信息。"""
    cleaned = key_store.validate_api_key(api_key)
    resolved_url = base_url or resolve_base_url()
    resolved_scheme = auth_scheme or resolve_auth_scheme()
    resp = http_request(
        "GET",
        "/vip/open/balance",
        base_url=resolved_url,
        api_key=cleaned,
        auth_scheme=resolved_scheme,
        timeout=timeout,
        opener=opener,
    )
    return _unwrap_data(resp)


def format_balance_brief(data: Mapping[str, Any]) -> str:
    remaining = data.get("remaining_quota") if data.get("remaining_quota") is not None else data.get("quota")
    monthly_used = data.get("monthly_used")
    monthly_limit = data.get("monthly_limit")
    plan_name = str(data.get("plan_name") or "").strip()
    parts: list[str] = []
    if remaining is not None:
        parts.append(f"可用算力 {remaining}")
    if monthly_used is not None and monthly_limit is not None:
        parts.append(f"本月已用 {monthly_used}/{monthly_limit}")
    if plan_name:
        parts.append(f"会员等级：{plan_name}")
    return "；".join(parts) if parts else "已验证可用"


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


_FRIENDLY_ERROR_MESSAGES: dict[str, str] = {
    "invalid_date": "日期格式或区间无效（invalid_date）：请使用 YYYY-MM-DD 格式，确保 start <= end 且为有效日历日期。",
    "date_range_too_large": "查询日期区间超限（DATE_RANGE_TOO_LARGE）：单次 query-data 含首尾最多支持 30 天，请缩短日期区间或分段查询。",
    "scope_denied": "API Key 权限不足（scope_denied）：请在官网「开发者 / API Key」重新申请并勾选对应接口所需 Scope 权限。",
    "insufficient_scope": "API Key 权限不足（insufficient_scope）：请在官网「开发者 / API Key」重新申请并勾选对应接口所需 Scope 权限。",
    "api_key_route_not_allowed": "当前 API Key 无权访问该接口路由（api_key_route_not_allowed）：请确认该能力已开放或检查 Key 权限配置。",
    "delegated_route_not_allowed": "当前 API Key 无权访问该接口路由（delegated_route_not_allowed）：请确认该能力已开放或检查 Key 权限配置。",
    "quota_insufficient": QUOTA_INSUFFICIENT_GUIDANCE,
    "invalid_api_key": "API Key 无效或已吊销（invalid_api_key）：请检查 ZHIQIAO_API_KEY 或重新运行 setup_key.py / login 配置有效 Key。",
    "api_key_invalid": "API Key 无效或已吊销（api_key_invalid）：请检查 ZHIQIAO_API_KEY 或重新运行 setup_key.py / login 配置有效 Key。",
    "rate_limited": "请求触发限流（rate_limited）：请按 Retry-After 稍候重试，避免短时间高频并发。",
    "quota_concurrency_limited": "触发算力并发上限（quota_concurrency_limited）：请等待当前在途任务完成后再发起新请求。",
    "daily_quota_exceeded": "已达当日算力或调用上限（daily_quota_exceeded）：请明日重试或前往官网升级套餐。",
    "too_many_ids": "指标数量超限（too_many_ids）：单次 query-data 最多支持 10 个指标 id6，请分批查询。",
    "too_many_codes": "标的数量超限（too_many_codes）：单次 query-data 最多支持 20 只标的，全市场筛选请改用 extract-data。",
    "invalid_id6": "指标 ID 无效（invalid_id6）：请先执行 list-catalog 检索真实 16 位公开 id6。",
    "ip_denied": "当前出口 IP 不在 API Key 白名单内（ip_denied）：请在官网「开发者 / API Key」更新 IP 白名单。",
}


def _enrich_friendly_error_message(code: str, message: str, default_msg: str) -> str:
    clean_code = str(code or "").strip()
    clean_msg = str(message or "").strip()
    friendly = _FRIENDLY_ERROR_MESSAGES.get(clean_code.lower())
    if not friendly:
        return clean_msg or default_msg
    if not clean_msg or clean_msg == default_msg or clean_msg.lower() == clean_code.lower():
        return friendly
    return clean_msg


def _unwrap_error_node(
    node: Any,
    default_msg: str,
    *,
    depth: int = 0,
) -> tuple[str | None, str | None, int | None]:
    if depth > 8 or node is None:
        return None, None, None
    if isinstance(node, str):
        s = node.strip()
        return (s, s, None) if s else (None, None, None)
    if isinstance(node, list):
        return "VALIDATION_ERROR", _format_validation_detail(node), None
    if not isinstance(node, Mapping):
        s = str(node).strip()
        return (s, s, None) if s else (None, None, None)

    quota_code: int | None = None
    raw_qc = node.get("quota_code")
    if isinstance(raw_qc, int) and not isinstance(raw_qc, bool):
        quota_code = raw_qc

    local_code: str | None = None
    for k in ("code", "error_code", "error"):
        val = node.get(k)
        if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val).strip():
            local_code = str(val).strip()
            break

    for nested_key in ("detail", "error", "message", "msg", "error_message", "data"):
        nested = node.get(nested_key)
        if nested is None:
            continue
        if isinstance(nested, Mapping):
            if nested_key == "data" and not any(
                k in nested for k in ("error", "message", "msg", "detail", "code", "error_code", "error_message")
            ):
                continue
            sub_code, sub_msg, sub_qc = _unwrap_error_node(nested, default_msg, depth=depth + 1)
            merged_qc = sub_qc if sub_qc is not None else quota_code
            merged_code = (
                sub_code
                if sub_code and sub_code != "HTTP_ERROR"
                else (local_code or sub_code)
            )
            if sub_msg or merged_code:
                return merged_code, sub_msg or merged_code, merged_qc
        elif isinstance(nested, list) and nested_key in ("detail", "message", "error"):
            return local_code or "VALIDATION_ERROR", _format_validation_detail(nested), quota_code

    local_msg: str | None = None
    for k in ("message", "msg", "error_message", "detail"):
        val = node.get(k)
        if isinstance(val, str) and val.strip():
            local_msg = val.strip()
            break

    if local_code or local_msg:
        if not local_code and isinstance(node.get("detail"), str) and node.get("detail", "").strip():
            d_str = node["detail"].strip()
            return d_str, d_str, quota_code
        return local_code or "HTTP_ERROR", local_msg or local_code or default_msg, quota_code
    return None, None, quota_code


_ERROR_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_.\-:]{1,128}$")


def extract_error_task_id(node: Any, *, depth: int = 0) -> str | None:
    if depth > 8 or not isinstance(node, Mapping):
        return None
    raw_tid = node.get("task_id")
    if isinstance(raw_tid, (str, int)) and not isinstance(raw_tid, bool):
        clean_tid = str(raw_tid).strip()
        if clean_tid and _ERROR_TASK_ID_RE.fullmatch(clean_tid):
            return clean_tid
    for nested_key in ("detail", "error", "message", "msg", "error_message", "data"):
        nested = node.get(nested_key)
        if not isinstance(nested, Mapping):
            continue
        if nested_key == "data" and not any(
            k in nested for k in ("task_id", "error", "message", "msg", "detail", "code", "error_code", "error_message")
        ):
            continue
        sub_tid = extract_error_task_id(nested, depth=depth + 1)
        if sub_tid:
            return sub_tid
    return None


def extract_error_fields(status_code: int, body: Any) -> tuple[str, str, int | None]:
    default_msg = f"HTTP {status_code}"
    if not isinstance(body, Mapping):
        return "HTTP_ERROR", default_msg, None

    code, message, quota_code = _unwrap_error_node(body, default_msg)
    final_code = (code or "HTTP_ERROR").strip() or "HTTP_ERROR"
    final_msg = _enrich_friendly_error_message(final_code, message or default_msg, default_msg)
    return final_code, final_msg, quota_code


def classify_error(status_code: int, raw_code: str, message: str, quota_code: int | None) -> str:
    lower = raw_code.strip().lower()
    msg_clean = message.strip()
    if status_code == 402 or quota_code == 4001 or lower in {"quota_insufficient", "4001"}:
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
    if (
        status_code == 503
        or lower in {
            "api_key_verify_unavailable", "quota_service_unavailable",
            "idempotency_unavailable", "idempotency_service_unavailable", "upstream_unavailable",
            "balance_service_unavailable",
        }
        or lower.endswith("_redis_unavailable")
    ):
        return "upstream_unavailable"
    if 300 <= status_code < 400:
        return "redirect_blocked"
    if 500 <= status_code < 600:
        return "server_error"
    return "http_error"


_QUOTA_PASSTHROUGH_KEYS = (
    "quota_cost",
    "storage_tier",
    "export_url",
    "cache_hit",
    "reserved",
    "released",
    "actual",
    "compute_quota_charged",
    "billing_source",
    "balance_after",
)


def _unwrap_data(payload: Mapping[str, Any]) -> dict[str, Any]:
    if "data" in payload:
        data = payload["data"]
        out = dict(data) if isinstance(data, Mapping) else {"result": data}
        if isinstance(payload.get("code_names"), Mapping) and "code_names" not in out:
            out["code_names"] = dict(payload["code_names"])
        for passthrough_key in _QUOTA_PASSTHROUGH_KEYS:
            if passthrough_key in payload and payload[passthrough_key] is not None and passthrough_key not in out:
                out[passthrough_key] = payload[passthrough_key]
        return out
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
        "User-Agent": f"zhiqiao-skills-cli/{__version__}",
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
        raw_task_id = extract_error_task_id(body)
        task_id = redact_secrets(raw_task_id, api_key) if raw_task_id else None
        category = classify_error(exc.code, code, message, quota_code)
        if category == "quota_insufficient" and QUOTA_INSUFFICIENT_GUIDANCE not in message:
            clean_msg = message.strip()
            if not clean_msg or clean_msg.lower() in {f"http {exc.code}", "quota_insufficient", "4001"}:
                message = QUOTA_INSUFFICIENT_GUIDANCE
            else:
                sep = "" if clean_msg.endswith(("。", "!", "！", ".", ";", "；")) else "。"
                message = f"{clean_msg}{sep}{QUOTA_INSUFFICIENT_GUIDANCE}"
        raise CliError(
            category,
            code,
            redact_secrets(message, api_key),
            status_code=exc.code,
            request_id=request_id,
            retry_after=retry_after,
            quota_code=quota_code,
            task_id=task_id,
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


def http_request_bytes(
    method: str,
    path: str,
    *,
    base_url: str,
    api_key: str,
    auth_scheme: str,
    query_params: Mapping[str, Any] | None = None,
    accept: str = "*/*",
    timeout: float = EXPORT_DEFAULT_TIMEOUT_SECONDS,
    opener: Callable[..., Any] = _NO_REDIRECT_OPENER,
) -> tuple[bytes, str, str | None]:
    """下载二进制响应（PDF/DOCX），禁止跟随 3xx 重定向，错误响应按 JSON 解析并脱敏。"""
    url = f"{base_url}{path}"
    if query_params:
        encoded = urllib.parse.urlencode(
            {k: ("true" if v is True else "false" if v is False else str(v)) for k, v in query_params.items()}
        )
        url = f"{url}?{encoded}"

    headers: dict[str, str] = {
        "Accept": accept,
        "User-Agent": f"zhiqiao-skills-cli/{__version__}",
    }
    if auth_scheme == "bearer":
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        headers["X-Api-Key"] = api_key

    req = urllib.request.Request(url, headers=headers, method=method.upper())
    try:
        with opener(req, timeout=timeout) as resp:
            content = resp.read()
            resp_headers = getattr(resp, "headers", None) or {}
            ctype = resp_headers.get("Content-Type", "") if hasattr(resp_headers, "get") else ""
            cdisp = resp_headers.get("Content-Disposition") if hasattr(resp_headers, "get") else None
            return content, str(ctype or ""), cdisp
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
        raw_task_id = extract_error_task_id(body)
        task_id = redact_secrets(raw_task_id, api_key) if raw_task_id else None
        category = classify_error(exc.code, code, message, quota_code)
        if category == "quota_insufficient" and QUOTA_INSUFFICIENT_GUIDANCE not in message:
            clean_msg = message.strip()
            if not clean_msg or clean_msg.lower() in {f"http {exc.code}", "quota_insufficient", "4001"}:
                message = QUOTA_INSUFFICIENT_GUIDANCE
            else:
                sep = "" if clean_msg.endswith(("。", "!", "！", ".", ";", "；")) else "。"
                message = f"{clean_msg}{sep}{QUOTA_INSUFFICIENT_GUIDANCE}"
        raise CliError(
            category,
            code,
            redact_secrets(message, api_key),
            status_code=exc.code,
            request_id=request_id,
            retry_after=retry_after,
            quota_code=quota_code,
            task_id=task_id,
        ) from None
    except (TimeoutError, socket.timeout):
        raise CliError("timeout", "REQUEST_TIMEOUT", f"请求超时（>{timeout:g}s）。") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise CliError("timeout", "REQUEST_TIMEOUT", f"请求超时（>{timeout:g}s）。") from None
        reason_name = type(exc.reason).__name__ if exc.reason is not None else "URLError"
        raise CliError("network_error", "NETWORK_ERROR", f"网络传输失败（{reason_name}）。") from None


def http_stream_to_file(
    method: str,
    path: str,
    target: Path,
    *,
    base_url: str,
    api_key: str,
    auth_scheme: str,
    query_params: Mapping[str, Any] | None = None,
    accept: str = "text/csv, application/json",
    timeout: float = EXPORT_DEFAULT_TIMEOUT_SECONDS,
    opener: Callable[..., Any] = _NO_REDIRECT_OPENER,
    chunk_size: int = 65536,
) -> tuple[int, str, str | None]:
    """流式分块下载全量 CSV 并原子落盘，禁止跟随 3xx 重定向，错误响应按 JSON 解析并脱敏。"""
    url = f"{base_url}{path}"
    if query_params:
        encoded = urllib.parse.urlencode(
            {k: ("true" if v is True else "false" if v is False else str(v)) for k, v in query_params.items()}
        )
        url = f"{url}?{encoded}"

    headers: dict[str, str] = {
        "Accept": accept,
        "User-Agent": f"zhiqiao-skills-cli/{__version__}",
    }
    if auth_scheme == "bearer":
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        headers["X-Api-Key"] = api_key

    target.parent.mkdir(parents=True, exist_ok=True)
    if target.parent.is_symlink() or target.is_symlink():
        raise CliError("validation_error", "SYMLINK_PATH_BLOCKED", "目标路径或其父目录为符号链接，已拒绝写入。")

    req = urllib.request.Request(url, headers=headers, method=method.upper())
    try:
        with opener(req, timeout=timeout) as resp:
            resp_headers = getattr(resp, "headers", None) or {}
            ctype = resp_headers.get("Content-Type", "") if hasattr(resp_headers, "get") else ""
            cdisp = resp_headers.get("Content-Disposition") if hasattr(resp_headers, "get") else None
            fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
            bytes_written = 0
            try:
                with os.fdopen(fd, "wb") as handle:
                    while True:
                        try:
                            chunk = resp.read(chunk_size)
                        except TypeError:
                            chunk = resp.read()
                            if chunk:
                                handle.write(chunk)
                                bytes_written += len(chunk)
                            break
                        if not chunk:
                            break
                        handle.write(chunk)
                        bytes_written += len(chunk)
                    handle.flush()
                os.replace(tmp_name, target)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return bytes_written, str(ctype or ""), cdisp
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
        raw_task_id = extract_error_task_id(body)
        task_id = redact_secrets(raw_task_id, api_key) if raw_task_id else None
        category = classify_error(exc.code, code, message, quota_code)
        if category == "quota_insufficient" and QUOTA_INSUFFICIENT_GUIDANCE not in message:
            clean_msg = message.strip()
            if not clean_msg or clean_msg.lower() in {f"http {exc.code}", "quota_insufficient", "4001"}:
                message = QUOTA_INSUFFICIENT_GUIDANCE
            else:
                sep = "" if clean_msg.endswith(("。", "!", "！", ".", ";", "；")) else "。"
                message = f"{clean_msg}{sep}{QUOTA_INSUFFICIENT_GUIDANCE}"
        raise CliError(
            category,
            code,
            redact_secrets(message, api_key),
            status_code=exc.code,
            request_id=request_id,
            retry_after=retry_after,
            quota_code=quota_code,
            task_id=task_id,
        ) from None
    except (TimeoutError, socket.timeout):
        raise CliError("timeout", "REQUEST_TIMEOUT", f"请求超时（>{timeout:g}s）。") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise CliError("timeout", "REQUEST_TIMEOUT", f"请求超时（>{timeout:g}s）。") from None
        reason_name = type(exc.reason).__name__ if exc.reason is not None else "URLError"
        raise CliError("network_error", "NETWORK_ERROR", f"网络传输失败（{reason_name}）。") from None


def _to_int_or_none(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    if isinstance(val, str):
        s = val.strip()
        if _INT_STR_RE.fullmatch(s):
            return int(s)
    return None


def build_billing_summary(data: Mapping[str, Any], *, default_search_zero: bool = False) -> dict[str, int | None]:
    billing = data.get("billing") if isinstance(data.get("billing"), Mapping) else {}
    raw_qc = data.get("quota_consumed")
    qc = raw_qc if isinstance(raw_qc, Mapping) else {}
    scalar_qc = None if isinstance(raw_qc, Mapping) else raw_qc
    meta = data.get("meta") if isinstance(data.get("meta"), Mapping) else {}

    def _pick(*candidates: Any) -> int | None:
        for item in candidates:
            parsed = _to_int_or_none(item)
            if parsed is not None:
                return parsed
        return None

    total_quota = _pick(
        billing.get("total_quota"), billing.get("quota_charged"), billing.get("compute_quota_charged"),
        billing.get("actual"), billing.get("quota_cost"), billing.get("amount"),
        qc.get("total_quota"), qc.get("compute_quota_charged"), qc.get("actual"), qc.get("amount"), scalar_qc,
        meta.get("quota_charged"), meta.get("compute_quota_charged"), meta.get("actual"), meta.get("quota_cost"), meta.get("total_quota"),
        data.get("quota_cost"), data.get("quota_charged"), data.get("compute_quota_charged"), data.get("actual"), data.get("total_quota"),
    )
    search_quota = _pick(billing.get("search_quota"), qc.get("search_quota"), meta.get("search_quota"), data.get("search_quota"))
    search_calls = _pick(billing.get("search_calls"), qc.get("search_calls"), meta.get("search_calls"), data.get("search_calls"))
    balance_after = _pick(
        billing.get("balance_after"), billing.get("remaining"), billing.get("remaining_quota"),
        qc.get("balance_after"), qc.get("remaining"),
        meta.get("balance_after"), meta.get("remaining"),
        data.get("balance_after"), data.get("remaining"),
    )
    if default_search_zero:
        if search_quota is None:
            search_quota = 0
        if search_calls is None:
            search_calls = 0
    out: dict[str, Any] = {
        "total_quota": total_quota,
        "search_quota": search_quota,
        "search_calls": search_calls,
        "balance_after": balance_after,
    }
    if (
        data.get("idempotent_replayed") is True
        or billing.get("idempotent_replayed") is True
        or meta.get("idempotent_replayed") is True
    ):
        out["idempotent_replayed"] = True
    return out


CONVERSATION_TIP = "下轮追问请携带此 conversation_id 以延续上下文"


def generate_conversation_id() -> str:
    """生成符合服务端安全字符约束（^[A-Za-z0-9_\\-]{1,64}$）的新会话 ID。"""
    return f"conv_{uuid.uuid4().hex[:16]}"


def build_execution_summary(payload: Mapping[str, Any]) -> dict[str, Any]:
    """从智能体任务响应中提取精简执行摘要（仅基于真实返回字段，缺失不臆造）。"""
    summary: dict[str, Any] = {}

    raw_status = payload.get("status")
    if isinstance(raw_status, str) and raw_status.strip():
        summary["status"] = raw_status.strip()

    plan_meta = payload.get("planner_output")
    plan_dict = plan_meta if isinstance(plan_meta, Mapping) else {}
    for cand in (
        plan_dict.get("intent_chinese_name"),
        plan_dict.get("intent"),
        payload.get("intent_chinese_name"),
        payload.get("intent"),
    ):
        if isinstance(cand, str) and cand.strip():
            summary["analysis_type"] = cand.strip()
            break

    raw_saved = payload.get("saved_to_report")
    if isinstance(raw_saved, bool):
        summary["saved_to_report"] = raw_saved

    raw_rid = payload.get("report_id")
    if raw_saved is not False and isinstance(raw_rid, str) and raw_rid.strip():
        summary["exportable_report_id"] = raw_rid.strip()

    review = payload.get("review_artifact")
    review_dict = review if isinstance(review, Mapping) else {}
    raw_limits = review_dict.get("limitations")
    if isinstance(raw_limits, list):
        cleaned_limits = [str(x).strip() for x in raw_limits if x is not None and str(x).strip()]
        if cleaned_limits:
            summary["limitations"] = cleaned_limits

    hard_gate = review_dict.get("hard_gate")
    hard_gate_dict = hard_gate if isinstance(hard_gate, Mapping) else {}
    incomplete_items = hard_gate_dict.get("incomplete_items")

    raw_incomplete = payload.get("has_incomplete_data")
    if not isinstance(raw_incomplete, bool):
        raw_incomplete = review_dict.get("has_incomplete_data")
    if not isinstance(raw_incomplete, bool):
        raw_incomplete = hard_gate_dict.get("has_incomplete_data")
    if not isinstance(raw_incomplete, bool) and isinstance(incomplete_items, list) and incomplete_items:
        raw_incomplete = True
    if isinstance(raw_incomplete, bool):
        summary["has_incomplete_data"] = raw_incomplete

    if raw_incomplete is True:
        inc_reason = ""
        for cand in (
            payload.get("incomplete_reason"),
            review_dict.get("incomplete_reason"),
            hard_gate_dict.get("incomplete_reason"),
        ):
            if isinstance(cand, str) and cand.strip():
                inc_reason = cand.strip()
                break
        if not inc_reason and isinstance(incomplete_items, list):
            parts = list(
                dict.fromkeys(
                    str(it.get("reason") or "").strip()
                    for it in incomplete_items
                    if isinstance(it, Mapping) and str(it.get("reason") or "").strip()
                )
            )
            inc_reason = "；".join(parts)
        if inc_reason:
            summary["incomplete_reason"] = inc_reason

    raw_failed_required = review_dict.get("has_failed_required")
    if not isinstance(raw_failed_required, bool):
        raw_failed_required = hard_gate_dict.get("has_failed_required")
    if isinstance(raw_failed_required, bool):
        summary["has_failed_required"] = raw_failed_required

    norm_status = raw_status.strip().lower() if isinstance(raw_status, str) else ""
    is_terminal_status = norm_status in (TERMINAL_SUCCESS_STATES | TERMINAL_FAILURE_STATES)

    raw_qc = payload.get("quota_consumed")
    if isinstance(raw_qc, Mapping):
        qc_amount = _to_int_or_none(raw_qc.get("amount"))
        qc_skipped = raw_qc.get("skipped") is True
        raw_msg = str(raw_qc.get("msg") or "").strip().rstrip("。； \t\r\n")
        if qc_skipped or (qc_amount == 0 and is_terminal_status):
            summary["zero_quota_early_exit"] = True
            summary["quota_note"] = (
                f"未扣减算力（{raw_msg}）" if raw_msg else "任务提前结束或跳过计费，本次未扣减算力。"
            )
        elif qc_amount == 0:
            if norm_status == "poll_error":
                base_note = "状态查询中断，请稍后重试确认结算"
            elif norm_status == "timeout":
                base_note = "轮询超时，状态未确认，请稍后查询确认结算"
            else:
                base_note = "执行中，完成后按实际结算"
            summary["quota_note"] = f"{base_note}（{raw_msg}）。" if raw_msg else f"{base_note}。"
    elif _to_int_or_none(raw_qc) == 0:
        if is_terminal_status:
            summary["zero_quota_early_exit"] = True
            summary["quota_note"] = "本次未扣减算力。"
        elif norm_status == "poll_error":
            summary["quota_note"] = "状态查询中断，请稍后重试确认结算。"
        elif norm_status == "timeout":
            summary["quota_note"] = "轮询超时，状态未确认，请稍后查询确认结算。"
        else:
            summary["quota_note"] = "执行中，完成后按实际结算。"

    screen_fields = _extract_agent_screen_fields(payload)
    if "pick_count" in screen_fields:
        summary["pick_count"] = screen_fields["pick_count"]
    if "id701" in screen_fields:
        summary["id701"] = screen_fields["id701"]

    raw_err = payload.get("error_message")
    if isinstance(raw_err, str) and raw_err.strip():
        summary["error_message"] = redact_secrets(raw_err.strip())

    return summary


def slim_reports_list(raw_items: Any) -> list[dict[str, Any]]:
    """过滤已删除记录并将历史报告列表裁剪为精简摘要（严禁包含 abstract/preview/正文全文）。"""
    if not isinstance(raw_items, list):
        return []
    reports: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        if item.get("deleted") is True:
            continue
        entry: dict[str, Any] = {
            "report_id": item.get("report_id"),
            "title": item.get("title"),
            "created_at": item.get("created_at"),
            "analysis_type": item.get("intent_chinese_name") or item.get("intent"),
            "conversation_id": item.get("conversation_id"),
            "task_id": item.get("task_id"),
        }
        if "status" in item and item.get("status") is not None:
            entry["status"] = item.get("status")
        reports.append(entry)
    return reports


def _escape_md_cell(val: Any) -> str:
    if val is None:
        return ""
    return str(val).replace("\r\n", " ").replace("\n", " ").replace("|", "\\|").strip()


def _render_md_table(columns: list[Any], rows: list[Any], title: str = "") -> str:
    cols = [_escape_md_cell(c) or f"列{i + 1}" for i, c in enumerate(columns)]
    if not cols:
        return f"**{title}**" if title else ""
    lines: list[str] = []
    if title:
        lines.extend([f"### {title}", ""])
    lines.append("| " + " | ".join(cols) + " |")
    lines.append("| " + " | ".join("---" for _ in cols) + " |")
    for row in rows:
        if isinstance(row, Mapping):
            cells = [_escape_md_cell(row.get(str(c), "")) for c in columns]
        elif isinstance(row, (list, tuple)):
            padded = list(row[: len(cols)]) + [""] * max(0, len(cols) - len(row))
            cells = [_escape_md_cell(v) for v in padded]
        else:
            cells = [_escape_md_cell(row)] + [""] * (len(cols) - 1)
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def render_card_to_markdown(card: Mapping[str, Any]) -> str:
    kind = str(card.get("type") or "").strip().lower()
    title = str(card.get("title") or card.get("name") or "").strip()

    columns = card.get("columns")
    rows = card.get("rows")
    if isinstance(columns, list) and columns and isinstance(rows, list):
        return _render_md_table(columns, rows, title=title)

    items = card.get("items")
    dict_items = [x for x in items if isinstance(x, Mapping)] if isinstance(items, list) else []

    if kind == "kpi" and dict_items:
        has_delta = any(x.get("delta") not in (None, "") for x in dict_items)
        cols = ["指标", "数值", "变化"] if has_delta else ["指标", "数值"]
        tbl_rows = [
            [x.get("label") or x.get("k") or x.get("name"), x.get("value") if x.get("value") is not None else x.get("v"), x.get("delta")]
            if has_delta
            else [x.get("label") or x.get("k") or x.get("name"), x.get("value") if x.get("value") is not None else x.get("v")]
            for x in dict_items
        ]
        return _render_md_table(cols, tbl_rows, title=title)

    if kind == "pie" and dict_items:
        tbl_rows = [[x.get("k") or x.get("label") or x.get("name"), x.get("v") if x.get("v") is not None else x.get("value")] for x in dict_items]
        return _render_md_table(["名称", "数值"], tbl_rows, title=title)

    if kind == "timeline" and dict_items:
        tbl_rows = [[x.get("date") or x.get("time") or "", x.get("title") or x.get("event") or "", x.get("desc") or x.get("description") or ""] for x in dict_items]
        return _render_md_table(["日期", "事件", "说明"], tbl_rows, title=title)

    if kind in ("kv", "metrics") and dict_items:
        tbl_rows = [[x.get("k") or x.get("key") or x.get("label") or x.get("name"), x.get("v") if x.get("v") is not None else x.get("value")] for x in dict_items]
        return _render_md_table(["指标", "数值"], tbl_rows, title=title)

    if kind == "quote":
        name_val = str(card.get("name") or "")
        code_val = str(card.get("code") or "")
        disp_name = f"{name_val}（{code_val}）" if code_val else name_val
        tbl_rows: list[list[Any]] = [["名称", disp_name], ["最新价", card.get("price")]]
        if card.get("change_pct") not in (None, ""):
            tbl_rows.append(["涨跌幅", card.get("change_pct")])
        for ex in card.get("extra") or []:
            if isinstance(ex, Mapping):
                tbl_rows.append([ex.get("k") or ex.get("label"), ex.get("v") if ex.get("v") is not None else ex.get("value")])
        return _render_md_table(["项目", "值"], tbl_rows, title=title)

    if isinstance(card.get("metrics"), list) and card["metrics"]:
        m_items = [x for x in card["metrics"] if isinstance(x, Mapping)]
        if m_items:
            if any("today" in x for x in m_items):
                tbl_rows = [[x.get("label"), x.get("today"), x.get("prev", "")] for x in m_items]
                return _render_md_table(["指标", "当日", "前值"], tbl_rows, title=title)
            tbl_rows = [[x.get("label") or x.get("name") or x.get("k"), x.get("value") if x.get("value") is not None else x.get("v")] for x in m_items]
            return _render_md_table(["指标", "数值"], tbl_rows, title=title)

    x_labels = card.get("x_labels") or card.get("x") or card.get("labels") or card.get("categories")
    bar_series = card.get("bar_series")
    line_series = card.get("line_series")
    if (
        isinstance(x_labels, list)
        and x_labels
        and (kind == "combo" or isinstance(bar_series, list) or isinstance(line_series, list))
    ):
        bar_dicts = [s for s in bar_series if isinstance(s, Mapping)] if isinstance(bar_series, list) else []
        line_dicts = [s for s in line_series if isinstance(s, Mapping)] if isinstance(line_series, list) else []
        if bar_dicts or line_dicts:
            left_axis = card.get("left_axis") if isinstance(card.get("left_axis"), Mapping) else {}
            right_axis = card.get("right_axis") if isinstance(card.get("right_axis"), Mapping) else {}
            l_unit = str(left_axis.get("unit") or "").strip()
            r_unit = str(right_axis.get("unit") or "").strip()

            def _col_title(name: str, unit: str) -> str:
                return f"{name}({unit})" if unit and unit not in name else name

            cols = (
                ["项目"]
                + [_col_title(str(b.get("name") or f"柱系列{i + 1}"), l_unit) for i, b in enumerate(bar_dicts)]
                + [_col_title(str(ln.get("name") or f"线系列{i + 1}"), r_unit) for i, ln in enumerate(line_dicts)]
            )
            all_s = [*bar_dicts, *line_dicts]
            tbl_rows = []
            for idx, x_lbl in enumerate(x_labels):
                vals: list[Any] = []
                for s in all_s:
                    raw_vals = s.get("values") if isinstance(s.get("values"), list) and s.get("values") else s.get("data")
                    vals.append(raw_vals[idx] if isinstance(raw_vals, list) and idx < len(raw_vals) else "")
                tbl_rows.append([x_lbl, *vals])
            return _render_md_table(cols, tbl_rows, title=title)

    series = card.get("series")
    if isinstance(x_labels, list) and x_labels and isinstance(series, list) and series:
        s_dicts = [s for s in series if isinstance(s, Mapping)]
        if s_dicts:
            cols = ["项目"] + [str(s.get("name") or f"系列{i + 1}") for i, s in enumerate(s_dicts)]
            tbl_rows = [
                [x_lbl] + [
                    (s.get("values") or s.get("data") or [])[idx]
                    if idx < len(s.get("values") or s.get("data") or [])
                    else ""
                    for s in s_dicts
                ]
                for idx, x_lbl in enumerate(x_labels)
            ]
            return _render_md_table(cols, tbl_rows, title=title)

    if isinstance(card.get("indicators"), list) and isinstance(series, list) and series:
        inds = [x for x in card["indicators"] if isinstance(x, Mapping)]
        s_dicts = [s for s in series if isinstance(s, Mapping)]
        if inds and s_dicts:
            cols = ["维度"] + [str(s.get("name") or f"系列{i + 1}") for i, s in enumerate(s_dicts)]
            tbl_rows = [
                [ind.get("name")] + [(s.get("values") or [])[i] if i < len(s.get("values") or []) else "" for s in s_dicts]
                for i, ind in enumerate(inds)
            ]
            return _render_md_table(cols, tbl_rows, title=title)

    if dict_items:
        keys: list[str] = []
        for it in dict_items:
            for k in it.keys():
                if k not in keys:
                    keys.append(str(k))
        if keys:
            return _render_md_table(keys, [[it.get(k, "") for k in keys] for it in dict_items], title=title)

    if isinstance(items, list) and items:
        prefix = f"### {title}\n\n" if title else ""
        return prefix + "\n".join(f"- {_escape_md_cell(it)}" for it in items)

    if isinstance(card.get("data"), Mapping) and card["data"]:
        return _render_md_table(["指标", "数值"], [[k, v] for k, v in card["data"].items()], title=title)

    fallback_rows = [
        [k, v]
        for k, v in card.items()
        if k not in {"id", "type", "title"} and not isinstance(v, (dict, list))
    ]
    if fallback_rows:
        return _render_md_table(["字段", "值"], fallback_rows, title=title)
    return f"> [{title or kind or '数据卡片'}]"


_ARTIFACT_COMBINED_RE = re.compile(
    r"\[\[artifact:(?P<inner>[^\r\n\]]*?)\]\]|\[\[artifact:[^\r\n\]]*",
    re.IGNORECASE,
)


def _transform_outside_code(text: str, transform: Any) -> str:
    if not text:
        return text
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    plain_buf: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    def _flush_plain() -> None:
        if not plain_buf:
            return
        chunk = "".join(plain_buf)
        plain_buf.clear()
        parts = re.split(r"(`+[^`\r\n]*?`+)", chunk)
        for idx, part in enumerate(parts):
            out.append(part if idx % 2 == 1 else transform(part))

    for line in lines:
        stripped = line.lstrip(" ")
        m = re.match(r"^(`{3,}|~{3,})", stripped)
        if m:
            tok = m.group(1)
            if not in_fence:
                _flush_plain()
                in_fence = True
                fence_char = tok[0]
                fence_len = len(tok)
                out.append(line)
                continue
            if tok[0] == fence_char and len(tok) >= fence_len and not stripped[len(tok):].strip():
                in_fence = False
                fence_char = ""
                fence_len = 0
                out.append(line)
                continue
        if in_fence:
            out.append(line)
        else:
            plain_buf.append(line)
    _flush_plain()
    return "".join(out)


def unwrap_artifact_refs(text: str) -> str:
    """将报告正文中的 ``[[artifact:<key>|<显示名>]]`` 剥离还原为纯文本显示名，并清除截断/畸形残留。"""
    if not isinstance(text, str) or not text or "[[artifact:" not in text.lower():
        return text or ""

    def _replace_segment(seg: str) -> str:
        def _sub(match: re.Match[str]) -> str:
            if not match.group(0).endswith("]]"):
                return ""
            inner = match.group("inner")
            if not inner or "|" not in inner:
                return ""
            parts = inner.split("|")
            return parts[-1].strip()

        return _ARTIFACT_COMBINED_RE.sub(_sub, seg)

    return _transform_outside_code(text, _replace_segment)


def expand_report_cards(markdown: str, cards: list[Mapping[str, Any]] | None) -> tuple[str, int]:
    text = unwrap_artifact_refs(str(markdown or "").replace("\r\n", "\n").replace("\r", "\n"))
    if "[[CARD:" not in text:
        return text, 0
    card_by_key: dict[str, Mapping[str, Any]] = {}
    card_list = [c for c in (cards or []) if isinstance(c, Mapping)]
    for card in card_list:
        if card.get("id") is not None:
            card_by_key[str(card["id"]).strip()] = card
    for idx, card in enumerate(card_list):
        card_by_key.setdefault(str(idx), card)
    for idx, card in enumerate(card_list):
        card_by_key.setdefault(str(idx + 1), card)

    replaced = 0

    def _sub(match: re.Match[str]) -> str:
        nonlocal replaced
        card = card_by_key.get(match.group(1))
        if card is None:
            return ""
        replaced += 1
        return render_card_to_markdown(card)

    expanded = _CARD_ANCHOR_RE.sub(_sub, text)
    expanded = re.sub(r"\n{3,}", "\n\n", expanded).strip()
    return expanded, replaced


def validate_report_id(report_id: str) -> str:
    raw = str(report_id or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise CliError("validation_error", "INVALID_REPORT_ID", "report_id 禁止包含控制字符。")
    cleaned = raw.strip()
    if not cleaned or ".." in cleaned or cleaned.startswith(".") or not _REPORT_ID_RE.fullmatch(cleaned):
        raise CliError("validation_error", "INVALID_REPORT_ID", "report_id 格式非法，禁止包含路径分隔符或特殊字符。")
    return cleaned


def validate_conversation_id(conversation_id: str | None) -> str | None:
    if conversation_id is None:
        return None
    if not isinstance(conversation_id, str) or not _CONVERSATION_ID_RE.fullmatch(conversation_id):
        raise CliError(
            "validation_error",
            "INVALID_CONVERSATION_ID",
            "conversation_id 格式非法：仅允许 1~64 位字母、数字、下划线(_)或短横线(-)。",
        )
    return conversation_id


def validate_detail_level(detail_level: str) -> str:
    if not isinstance(detail_level, str):
        raise CliError("validation_error", "INVALID_DETAIL_LEVEL", "detail-level 仅允许 summary 或 full。")
    norm = detail_level.strip().lower()
    if norm not in _VALID_DETAIL_LEVELS:
        raise CliError("validation_error", "INVALID_DETAIL_LEVEL", f"detail-level 仅允许 summary 或 full，收到：{detail_level!r}。")
    return norm


_BACKTEST_HEAVY_KEYS = frozenset({
    "nav_series", "equity_curve", "daily_nav", "daily_returns", "returns_series",
    "dates", "values", "curve", "net_value", "net_values", "benchmark_curve",
    "benchmark_values", "positions", "daily_positions", "holdings", "daily_holdings",
    "trades", "trade_records", "orders", "transactions", "executions", "signals",
    "daily_pnl", "drawdown_series", "records", "series", "kline", "bars", "details",
    "daily_detail", "position_history", "trade_history",
})

_ICIR_HEAVY_KEYS = frozenset({
    "ic_series", "rank_ic_series", "daily_ic", "daily_rank_ic", "ic_dates", "dates",
    "layer_nav", "layer_curves", "layer_series", "group_nav", "group_curves",
    "long_short_nav", "long_short_series", "period_details", "daily_details",
    "details", "records", "series", "values", "cum_ic", "cumulative_ic",
})

_STRATEGY_HEAVY_KEYS = frozenset({
    "ast", "nodes", "tree", "graph", "edges", "blocks", "conditions", "rules",
    "steps", "strategy_json", "config", "raw_config", "formula_tree", "expressions",
    "factors", "signals", "buy_rules", "sell_rules", "children", "workflow", "dag",
})


def _count_structure_size(val: Any) -> int:
    if isinstance(val, list):
        return len(val)
    if isinstance(val, Mapping):
        total = len(val)
        for v in val.values():
            if isinstance(v, (list, Mapping)):
                total += len(v)
        return total
    if isinstance(val, str):
        return len(val)
    return 1


def _slim_mapping_recursive(
    data: Mapping[str, Any],
    *,
    heavy_keys: frozenset[str],
    protected_keys: frozenset[str],
    list_threshold: int,
    trimmed_fields: dict[str, int],
    prefix: str = "",
    trim_heavy_dicts: bool = False,
    depth: int = 0,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in data.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        key_lower = str(key).lower()
        if key in protected_keys:
            out[key] = val
            continue
        if isinstance(val, list):
            if key_lower in heavy_keys or len(val) > list_threshold:
                trimmed_fields[path] = len(val)
                continue
            out[key] = val
            continue
        if isinstance(val, Mapping):
            if trim_heavy_dicts and (key_lower in heavy_keys or _count_structure_size(val) > 30):
                trimmed_fields[path] = _count_structure_size(val)
                continue
            if depth < 2:
                out[key] = _slim_mapping_recursive(
                    val,
                    heavy_keys=heavy_keys,
                    protected_keys=protected_keys,
                    list_threshold=list_threshold,
                    trimmed_fields=trimmed_fields,
                    prefix=path,
                    trim_heavy_dicts=trim_heavy_dicts,
                    depth=depth + 1,
                )
            else:
                out[key] = dict(val)
            continue
        if trim_heavy_dicts and isinstance(val, str) and key_lower in heavy_keys and len(val) > 2000:
            trimmed_fields[path] = len(val)
            continue
        out[key] = val
    return out


def slim_backtest_detail(data: Mapping[str, Any], detail_level: str = "summary") -> dict[str, Any]:
    level = validate_detail_level(detail_level)
    if level == "full":
        return {"detail_level": "full", **dict(data)}
    trimmed: dict[str, int] = {}
    protected = frozenset({
        "total_return", "annual_return", "max_drawdown", "sharpe", "win_rate", "metrics_summary",
        "task_id", "id501", "name", "strategy_name", "title", "status",
        "start_date", "end_date", "benchmark", "summary", "metrics",
    })
    slimmed = _slim_mapping_recursive(
        data, heavy_keys=_BACKTEST_HEAVY_KEYS, protected_keys=protected,
        list_threshold=20, trimmed_fields=trimmed,
    )
    extracted = _extract_backtest_metrics(data)
    for mk, mv in extracted.items():
        if mv is not None and slimmed.get(mk) is None:
            slimmed[mk] = mv
    slimmed["detail_level"] = "summary"
    slimmed["trimmed_fields"] = trimmed
    if trimmed:
        slimmed["detail_hint"] = "已按 detail_level='summary' 裁剪逐日净值/持仓/成交明细数组；如需完整明细请传 --detail-level full。"
    return slimmed


def slim_factor_icir(data: Mapping[str, Any], detail_level: str = "summary") -> dict[str, Any]:
    level = validate_detail_level(detail_level)
    if level == "full":
        return {"detail_level": "full", **dict(data)}
    trimmed: dict[str, int] = {}
    protected = frozenset({
        "task_id", "status", "summary", "billing", "quota_consumed", "meta",
        "progress", "message", "hint", "poll_path", "stop_path", "poll_tool", "stop_tool",
        "ic_mean", "ir", "ic_positive_prob", "win_rate", "long_short_direction", "long_short_return",
        "rank_ic_mean", "rank_ic_ir", "layer_summary", "group_summary",
        "cache_hit", "billing_source", "compute_quota_charged", "quota_cost", "quota_charged",
        "total_quota", "reserved", "released", "actual", "balance_after",
    })
    slimmed = _slim_mapping_recursive(
        data, heavy_keys=_ICIR_HEAVY_KEYS, protected_keys=protected,
        list_threshold=25, trimmed_fields=trimmed,
    )
    slimmed["detail_level"] = "summary"
    slimmed["trimmed_fields"] = trimmed
    if trimmed:
        slimmed["detail_hint"] = "已按 detail_level='summary' 裁剪逐日 IC 序列/明细数组；如需完整序列请传 --detail-level full。"
    return slimmed


_SENSITIVE_STRATEGY_KEYS = frozenset({
    "token",
    "access_token",
    "refresh_token",
    "session_token",
    "auth_token",
    "secret_token",
    "api_token",
})


def _strip_sensitive_fields(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return {
            k: _strip_sensitive_fields(v)
            for k, v in obj.items()
            if str(k).strip().lower() not in _SENSITIVE_STRATEGY_KEYS
        }
    if isinstance(obj, list):
        return [_strip_sensitive_fields(item) for item in obj]
    return obj


def slim_strategy_detail(data: Mapping[str, Any], detail_level: str = "summary") -> dict[str, Any]:
    level = validate_detail_level(detail_level)
    sanitized = _strip_sensitive_fields(data)
    if not isinstance(sanitized, dict):
        sanitized = {}
    if level == "full":
        return {"detail_level": "full", **sanitized}
    trimmed: dict[str, int] = {}
    protected = frozenset({
        "id501", "name", "strategy_name", "title", "description", "desc",
        "summary", "status", "type", "category", "period", "period_type",
        "stock_pool", "benchmark", "created_at", "updated_at", "tags", "version",
    })
    slimmed = _slim_mapping_recursive(
        sanitized, heavy_keys=_STRATEGY_HEAVY_KEYS, protected_keys=protected,
        list_threshold=20, trimmed_fields=trimmed, trim_heavy_dicts=True,
    )
    slimmed["detail_level"] = "summary"
    slimmed["trimmed_fields"] = trimmed
    if trimmed:
        slimmed["detail_hint"] = "已按 detail_level='summary' 裁剪策略嵌套节点/配置；如需完整配置请传 --detail-level full。"
    return slimmed


def slim_query_data(data: Mapping[str, Any], max_rows_preview: int = 100) -> dict[str, Any]:
    if isinstance(max_rows_preview, bool) or not isinstance(max_rows_preview, int) or max_rows_preview < 1:
        raise CliError("validation_error", "INVALID_MAX_ROWS_PREVIEW", "max-rows-preview 必须为 >= 1 的整数。")
    out = dict(data)
    rows = out.get("rows")
    if isinstance(rows, list):
        total_rows = len(rows)
        if total_rows > max_rows_preview:
            out["rows"] = rows[:max_rows_preview]
            out["truncated"] = True
            out["returned_rows"] = max_rows_preview
            out["total_rows"] = total_rows
            out["truncation_hint"] = (
                f"共返回 {total_rows} 行，已按 max_rows_preview={max_rows_preview} 截断预览；"
                "建议缩小日期区间或标的范围，或调大 --max-rows-preview。"
            )
        else:
            out["truncated"] = False
            out["returned_rows"] = total_rows
            out["total_rows"] = total_rows
    else:
        out["truncated"] = False
        out["returned_rows"] = 0
        out["total_rows"] = 0
    return out


def enrich_query_data_code_names(data: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """消费后端顶层 code_names 映射，为 query-data 预览行补充证券简称并提取去重 (code, name) 列表。"""
    out = dict(data)
    raw_map = out.get("code_names")
    if not isinstance(raw_map, Mapping) or not raw_map:
        return out, []

    lookup: dict[str, str] = {}
    for raw_k, raw_v in raw_map.items():
        if raw_v is None:
            continue
        name = str(raw_v).strip()
        if not name:
            continue
        full_k, bare_k = _normalize_stock_code_variants(raw_k)
        if full_k:
            lookup[full_k] = name
        if bare_k:
            lookup.setdefault(bare_k, name)

    if not lookup:
        return out, []

    def _resolve_name(raw_code: Any) -> str:
        full_c, bare_c = _normalize_stock_code_variants(raw_code)
        if full_c and full_c in lookup:
            return lookup[full_c]
        if bare_c and bare_c in lookup:
            return lookup[bare_c]
        return ""

    seen_keys: set[str] = set()
    stocks: list[dict[str, str]] = []

    def _record_stock(raw_code: Any, matched_name: str) -> None:
        code_str = str(raw_code or "").strip()
        if not code_str or not matched_name:
            return
        full_c, bare_c = _normalize_stock_code_variants(code_str)
        dedup_key = bare_c or full_c or code_str
        if dedup_key not in seen_keys:
            seen_keys.add(dedup_key)
            stocks.append({"code": code_str, "name": matched_name})

    rows = out.get("rows")
    columns = out.get("columns")
    if isinstance(rows, list) and rows:
        if isinstance(columns, list) and isinstance(rows[0], (list, tuple)):
            lower_cols = [str(c).strip().lower() for c in columns]
            code_idx = -1
            for cand in ("code", "ts_code", "symbol", "stock_code", "证券代码"):
                if cand in lower_cols:
                    code_idx = lower_cols.index(cand)
                    break
            has_stock_name_col = any(c in ("stock_name", "证券简称", "股票简称", "简称") for c in lower_cols)
            if code_idx >= 0:
                matched_names: list[str] = []
                any_matched = False
                for r in rows:
                    if isinstance(r, (list, tuple)) and code_idx < len(r):
                        m = _resolve_name(r[code_idx])
                        if m:
                            any_matched = True
                            _record_stock(r[code_idx], m)
                        matched_names.append(m)
                    else:
                        matched_names.append("")
                if any_matched and not has_stock_name_col:
                    insert_pos = code_idx + 1
                    new_cols = list(columns)
                    new_cols.insert(insert_pos, "stock_name")
                    new_rows: list[Any] = []
                    for r, m in zip(rows, matched_names):
                        if isinstance(r, (list, tuple)) and code_idx < len(r):
                            r_list = list(r)
                            r_list.insert(insert_pos, m)
                            new_rows.append(r_list)
                        else:
                            new_rows.append(r)
                    out["columns"] = new_cols
                    out["rows"] = new_rows
        elif isinstance(rows[0], Mapping):
            new_dict_rows: list[Any] = []
            for r in rows:
                if not isinstance(r, Mapping):
                    new_dict_rows.append(r)
                    continue
                r_copy = dict(r)
                code_val = None
                for ck in ("code", "ts_code", "symbol", "stock_code", "证券代码"):
                    if r_copy.get(ck) is not None and str(r_copy.get(ck)).strip():
                        code_val = r_copy[ck]
                        break
                if code_val is not None:
                    m = _resolve_name(code_val)
                    if m:
                        _record_stock(code_val, m)
                        if not str(r_copy.get("stock_name") or "").strip():
                            r_copy["stock_name"] = m
                        if "name" not in r_copy:
                            r_copy["name"] = m
                new_dict_rows.append(r_copy)
            out["rows"] = new_dict_rows

    if not stocks:
        for raw_k, raw_v in raw_map.items():
            name = str(raw_v or "").strip()
            if name:
                _record_stock(raw_k, name)

    if stocks:
        out["stocks"] = stocks
    return out, stocks


def format_stocks_note(stocks: list[Mapping[str, Any]], *, max_display: int = 5) -> str:
    if not stocks:
        return ""
    pairs = [
        f"{str(s.get('code') or '').strip()}（{str(s.get('name') or '').strip()}）"
        for s in stocks
        if str(s.get("code") or "").strip() and str(s.get("name") or "").strip()
    ]
    if not pairs:
        return ""
    if len(pairs) > max_display:
        shown = "、".join(pairs[:max_display])
        return f"标的：{shown} 等 {len(pairs)} 只"
    return f"标的：{'、'.join(pairs)}"


def slim_report_text(
    data: Mapping[str, Any],
    *,
    include_full_text: bool = False,
    max_chars: int = REPORT_PREVIEW_MAX_CHARS,
    exported_file: str | None = None,
) -> dict[str, Any]:
    out = dict(data)
    full_text = str(out.get("final_result") or out.get("markdown") or out.get("content") or "")
    total_chars = len(full_text)
    if exported_file:
        out["exported_file"] = exported_file
    if not include_full_text and total_chars > max_chars:
        preview = full_text[:max_chars]
        out["final_result"] = preview
        for alt_key in ("markdown", "content"):
            if isinstance(out.get(alt_key), str) and len(out[alt_key]) > max_chars:
                out[alt_key] = out[alt_key][:max_chars]
        out["content_truncated"] = True
        out["total_chars"] = total_chars
        out["preview_chars"] = len(preview)
        if exported_file:
            out["full_text_hint"] = (
                f"完整正文（共 {total_chars} 字）已落盘至 {exported_file}；"
                "如需在响应中返回全量正文请传 --include-full-text。"
            )
        else:
            out["full_text_hint"] = (
                f"正文共 {total_chars} 字，已截取前 {max_chars} 字预览；"
                "如需全量正文请传 --include-full-text，或调用 export-report 免费落盘。"
            )
    else:
        out["content_truncated"] = False
        out["total_chars"] = total_chars
    return out


def validate_export_path(output_path: str, fmt: str) -> tuple[str, Path]:
    norm_fmt = str(fmt or "").strip().lower()
    if norm_fmt not in EXPORT_FORMAT_SPECS:
        raise CliError("validation_error", "INVALID_EXPORT_FORMAT", f"不支持的导出格式：{fmt!r}（仅支持 pdf / docx / markdown）。")
    raw_input = str(output_path or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_input):
        raise CliError("validation_error", "INVALID_OUTPUT_PATH", "output_path 禁止包含控制字符。")
    raw_str = raw_input.strip()
    if not raw_str:
        raise CliError("validation_error", "INVALID_OUTPUT_PATH", "output_path 不能为空。")
    if raw_str.endswith(("/", "\\")):
        raise CliError("validation_error", "INVALID_OUTPUT_PATH", "output_path 不能以目录分隔符结尾。")
    if _DRIVE_REL_RE.match(raw_str):
        raise CliError("validation_error", "PATH_TRAVERSAL_BLOCKED", "output_path 禁止使用驱动器相对路径。")
    raw_parts = [p for p in re.split(r"[\\/]+", raw_str) if p]
    if ".." in raw_parts:
        raise CliError("validation_error", "PATH_TRAVERSAL_BLOCKED", "output_path 禁止包含 '..' 路径穿越段。")

    raw_path = Path(raw_str)
    if (raw_path.drive and not raw_path.root) or (os.name == "nt" and not raw_path.drive and bool(raw_path.root)):
        raise CliError("validation_error", "PATH_TRAVERSAL_BLOCKED", "output_path 必须为明确的相对路径或带盘符绝对路径。")
    allowed_exts = EXPORT_FORMAT_SPECS[norm_fmt]["extensions"]
    if raw_path.suffix.lower() not in allowed_exts:
        raise CliError(
            "validation_error",
            "INVALID_OUTPUT_EXTENSION",
            f"output_path 扩展名与格式 {norm_fmt} 不匹配（仅允许 {sorted(allowed_exts)}）。",
        )

    cwd_resolved = Path.cwd().resolve()
    is_relative = not raw_path.is_absolute()
    candidate = (cwd_resolved / raw_path) if is_relative else raw_path
    for ancestor in [candidate, *candidate.parents]:
        if ancestor.exists() or ancestor.is_symlink():
            if ancestor.is_symlink():
                raise CliError("validation_error", "SYMLINK_PATH_BLOCKED", f"output_path 包含符号链接，已拒绝写入：{ancestor}")
        if is_relative and ancestor == cwd_resolved:
            break

    if candidate.exists() and candidate.is_dir():
        raise CliError("validation_error", "INVALID_OUTPUT_PATH", "output_path 不能指向已有目录。")

    parent_resolved = candidate.parent.resolve()
    final_resolved = parent_resolved / candidate.name
    if is_relative:
        try:
            final_resolved.relative_to(cwd_resolved)
        except ValueError:
            raise CliError("validation_error", "PATH_TRAVERSAL_BLOCKED", "相对 output_path 解析后越出当前工作目录，已拒绝写入。") from None
    return norm_fmt, final_resolved


def verify_export_magic(content: bytes, fmt: str) -> None:
    magic = EXPORT_FORMAT_SPECS[fmt]["magic"]
    if magic is not None and not content.startswith(magic):
        raise CliError("http_error", "INVALID_EXPORT_CONTENT", f"服务端返回的 {fmt.upper()} 内容未通过文件头魔数校验。")


def atomic_write_bytes(target: Path, data: bytes) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.parent.is_symlink() or target.is_symlink():
        raise CliError("validation_error", "SYMLINK_PATH_BLOCKED", "目标路径或其父目录为符号链接，已拒绝写入。")
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return len(data)


def validate_task_id(task_id: str) -> str:
    raw = str(task_id or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise CliError("validation_error", "INVALID_TASK_ID", "task_id 禁止包含控制字符。")
    cleaned = raw.strip()
    if not cleaned or ".." in cleaned or cleaned.startswith(".") or not _REPORT_ID_RE.fullmatch(cleaned):
        raise CliError("validation_error", "INVALID_TASK_ID", "task_id 格式非法，禁止包含路径分隔符或特殊字符。")
    return cleaned


def validate_csv_export_path(output_path: str | None, *, task_id: str) -> Path:
    clean_tid = validate_task_id(task_id)
    raw_input = str(output_path or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_input):
        raise CliError("validation_error", "INVALID_EXPORT_PATH", "output_path 禁止包含控制字符。")
    raw_str = raw_input.strip()
    if not raw_str:
        raw_str = f"zhiqiao_extract_{clean_tid}.csv"
    if raw_str.endswith(("/", "\\")):
        raise CliError("validation_error", "INVALID_EXPORT_PATH", "output_path 不能以目录分隔符结尾。")
    if _DRIVE_REL_RE.match(raw_str):
        raise CliError("validation_error", "INVALID_EXPORT_PATH", "output_path 禁止使用驱动器相对路径。")
    raw_parts = [p for p in re.split(r"[\\/]+", raw_str) if p]
    if ".." in raw_parts:
        raise CliError("validation_error", "PATH_TRAVERSAL_BLOCKED", "output_path 禁止包含 '..' 路径穿越段。")
    raw_path = Path(raw_str)
    if (raw_path.drive and not raw_path.root) or (os.name == "nt" and not raw_path.drive and bool(raw_path.root)):
        raise CliError("validation_error", "INVALID_EXPORT_PATH", "output_path 必须为明确的相对路径或带盘符绝对路径。")
    if raw_path.suffix.lower() != ".csv":
        raise CliError("validation_error", "EXTENSION_MISMATCH", "output_path 必须以 .csv 结尾。")

    cwd_resolved = Path.cwd().resolve()
    is_relative = not raw_path.is_absolute()
    candidate = (cwd_resolved / raw_path) if is_relative else raw_path
    for ancestor in [candidate, *candidate.parents]:
        if ancestor.exists() or ancestor.is_symlink():
            if ancestor.is_symlink():
                raise CliError("validation_error", "SYMLINK_PATH_BLOCKED", f"output_path 包含符号链接，已拒绝写入：{ancestor}")
        if is_relative and ancestor == cwd_resolved:
            break
    if candidate.exists() and candidate.is_dir():
        raise CliError("validation_error", "INVALID_EXPORT_PATH", "output_path 不能指向已有目录。")
    parent_resolved = candidate.parent.resolve()
    final_resolved = parent_resolved / candidate.name
    if is_relative:
        try:
            final_resolved.relative_to(cwd_resolved)
        except ValueError:
            raise CliError("validation_error", "PATH_TRAVERSAL_BLOCKED", "相对 output_path 解析后越出当前工作目录，已拒绝写入。") from None
    return final_resolved


def summarize_csv_file(target: Path, *, preview_limit: int = CSV_PREVIEW_MAX_ROWS) -> dict[str, Any]:
    columns: list[str] = []
    preview_rows: list[dict[str, str]] = []
    total_rows = 0
    with target.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if header is not None:
            columns = [str(col) for col in header]
            for row in reader:
                total_rows += 1
                if len(preview_rows) < preview_limit:
                    if columns:
                        padded = list(row) + [""] * max(0, len(columns) - len(row))
                        preview_rows.append({col: padded[idx] for idx, col in enumerate(columns)})
                    else:
                        preview_rows.append({f"col_{idx}": val for idx, val in enumerate(row)})
    return {
        "columns": columns,
        "total_rows": total_rows,
        "preview_rows": preview_rows,
        "truncated": total_rows > len(preview_rows),
    }


def _suggest_catalog_keyword(bad_ids: list[str]) -> str:
    joined = " ".join(bad_ids).lower()
    if "close" in joined:
        return "收盘价"
    if "pe" in joined:
        return "市盈率"
    if "pb" in joined:
        return "市净率"
    return "收盘价"


_AGENT_BASE_WHITELIST: tuple[str, ...] = (
    "task_id", "status", "progress", "stage", "message", "error_message", "error",
    "created_at", "updated_at", "completed_at", "finished_at",
    "conversation_id", "report_id", "saved_to_report", "title", "analysis_type", "intent", "intent_chinese_name",
    "speed_mode", "enable_search", "idempotent_replayed",
)

_AGENT_SUCCESS_EXTRA_WHITELIST: tuple[str, ...] = (
    "content_truncated", "total_chars", "preview_chars", "full_text_hint",
    "exported_file", "export", "expanded_cards_count", "card_count", "cards_inlined",
)


_AGENT_PICK_FIELDS: tuple[str, ...] = ("code", "name", "change_pct", "rank")


def _project_agent_picks(raw_picks: Any) -> list[dict[str, Any]]:
    """将 picks 严格白名单投影为含 code/name/change_pct/rank 的精简列表，过滤无关内部字段。"""
    if not isinstance(raw_picks, list):
        return []
    projected: list[dict[str, Any]] = []
    for item in raw_picks:
        if not isinstance(item, Mapping):
            continue
        row: dict[str, Any] = {}
        for key in _AGENT_PICK_FIELDS:
            if key not in item:
                continue
            val = item[key]
            if isinstance(val, bool) or not isinstance(val, (str, int, float)):
                continue
            row[key] = val
        if row:
            projected.append(row)
    return projected


def _clean_id701(val: Any) -> str | int | None:
    """安全规范化 id701（仅接受非空字符串或非 bool 整数）。"""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        cleaned = val.strip()
        return cleaned if cleaned else None
    return None


def _extract_screen_fields_from_exec_results(exec_results: Any) -> dict[str, Any]:
    """从 execution_results[].api_results[] 提取选股字段，优先最新成功的 smartstock-screen。"""
    if not isinstance(exec_results, list):
        return {}
    preferred: list[Mapping[str, Any]] = []
    fallback: list[Mapping[str, Any]] = []
    for exec_item in reversed(exec_results):
        if not isinstance(exec_item, Mapping):
            continue
        api_results = exec_item.get("api_results")
        if not isinstance(api_results, list):
            continue
        exec_skill = str(exec_item.get("skill_name") or "").strip()
        for api_item in reversed(api_results):
            if not isinstance(api_item, Mapping) or api_item.get("success") is not True:
                continue
            data = api_item.get("data")
            if not isinstance(data, Mapping):
                continue
            api_skill = str(api_item.get("skill_name") or exec_skill).strip()
            has_pick_or_id = (
                "id701" in data
                or isinstance(data.get("picks"), list)
                or _to_int_or_none(data.get("pick_count")) is not None
            )
            if api_skill == "smartstock-screen":
                preferred.append(data)
            elif has_pick_or_id:
                fallback.append(data)

    candidates = preferred + fallback
    out: dict[str, Any] = {}
    picks_source: Mapping[str, Any] | None = None
    for cand in candidates:
        if "picks" not in out and isinstance(cand.get("picks"), list):
            proj = _project_agent_picks(cand.get("picks"))
            if proj or len(cand["picks"]) == 0:
                out["picks"] = proj
                picks_source = cand
                raw_cnt = _to_int_or_none(cand.get("pick_count"))
                out["pick_count"] = raw_cnt if (raw_cnt is not None and raw_cnt >= 0) else len(proj)
                cid = _clean_id701(cand.get("id701"))
                if cid is not None:
                    out["id701"] = cid
        if picks_source is not None and "id701" in out:
            break

    if "pick_count" not in out:
        for cand in candidates:
            raw_cnt = _to_int_or_none(cand.get("pick_count"))
            if raw_cnt is not None and raw_cnt >= 0:
                out["pick_count"] = raw_cnt
                break

    if "id701" not in out:
        for cand in candidates:
            cid = _clean_id701(cand.get("id701"))
            if cid is not None:
                out["id701"] = cid
                break

    return out


def _extract_agent_screen_fields(payload: Mapping[str, Any]) -> dict[str, Any]:
    """提取选股结果字段（picks / pick_count / id701）：顶层优先，缺失回退 execution_results 与 plan_rounds。"""
    out: dict[str, Any] = {}
    top_picks = payload.get("picks")
    if isinstance(top_picks, list):
        proj = _project_agent_picks(top_picks)
        if proj or len(top_picks) == 0:
            out["picks"] = proj

    top_cnt = _to_int_or_none(payload.get("pick_count"))
    if top_cnt is not None and top_cnt >= 0:
        out["pick_count"] = top_cnt
    elif "picks" in out:
        out["pick_count"] = len(out["picks"])

    top_id701 = _clean_id701(payload.get("id701"))
    if top_id701 is not None:
        out["id701"] = top_id701

    if "picks" in out and "pick_count" in out and "id701" in out:
        return out

    sources: list[Any] = [payload.get("execution_results")]
    plan_rounds = payload.get("plan_rounds")
    if isinstance(plan_rounds, list):
        for rnd in reversed(plan_rounds):
            if isinstance(rnd, Mapping):
                sources.append(rnd.get("execution_results"))

    for exec_results in sources:
        nested = _extract_screen_fields_from_exec_results(exec_results)
        if not nested:
            continue
        if "picks" not in out and "picks" in nested:
            out["picks"] = nested["picks"]
            if "pick_count" not in out and "pick_count" in nested:
                out["pick_count"] = nested["pick_count"]
        elif "pick_count" not in out and "pick_count" in nested:
            out["pick_count"] = nested["pick_count"]
        if "id701" not in out and "id701" in nested:
            out["id701"] = nested["id701"]
        if "picks" in out and "pick_count" in out and "id701" in out:
            break

    return out


_EXTRACT_FAILED_STATUSES: frozenset[str] = frozenset({"error", "failed", "timeout", "not_ready"})
_MAX_EXTRACT_DETAILS = 50
_EXTRACT_DETAIL_OUTPUT_KEYS: tuple[str, ...] = (
    "task_id",
    "round",
    "task_index",
    "item_key",
    "title",
    "total_rows",
    "stored_rows",
    "preview_rows",
    "has_more",
    "truncated",
    "storage_tier",
    "has_detail",
    "detail_omitted_reason",
    "detail_url",
    "export_url",
)


def _clean_non_empty_str(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        parts = [str(x).strip() for x in val if isinstance(x, str) and x.strip()]
        return "、".join(parts)
    return ""


def _clean_url_str(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    cleaned = val.strip()
    return redact_secrets(cleaned) if cleaned else ""


def _parse_row_count_metric(val: Any) -> int | None:
    if not isinstance(val, str):
        return None
    s = val.strip().replace(",", "")
    if s.endswith("行"):
        s = s[:-1].strip()
    if s.isdigit():
        return int(s)
    return None


def _build_extract_detail_urls(
    task_id: str,
    round_no: int,
    task_index: int,
    item_key: str,
) -> tuple[str, str]:
    safe_tid = urllib.parse.quote(task_id, safe="")
    ik_q = f"&item_key={urllib.parse.quote(item_key, safe='')}" if item_key else ""
    detail_url = (
        f"/zhiqiaoAgent/api/task/{safe_tid}/extract_detail"
        f"?round={round_no}&task_index={task_index}{ik_q}&page=1&page_size=50"
    )
    export_url = (
        f"/zhiqiaoAgent/api/task/{safe_tid}/extract_detail/export"
        f"?format=csv&round={round_no}&task_index={task_index}{ik_q}"
    )
    return detail_url, export_url


def _extract_agent_extract_details(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """从 artifacts / display_tables / execution_results 提取精简去重的 extract_detail 分页句柄（不含行数组）。"""
    top_task_id = _clean_non_empty_str(payload.get("task_id"))
    raw_cur_round = _to_non_negative_int_or_none(payload.get("current_round"))
    default_round = raw_cur_round if (raw_cur_round is not None and raw_cur_round > 0) else 1

    merged: dict[tuple[str, int, int, str], dict[str, Any]] = {}
    order: list[tuple[str, int, int, str]] = []

    def _record(cand: dict[str, Any]) -> None:
        eff_tid = _clean_non_empty_str(cand.get("task_id")) or top_task_id
        rnd = cand.get("round")
        eff_round = rnd if isinstance(rnd, int) and not isinstance(rnd, bool) and rnd >= 0 else default_round
        tidx = cand.get("task_index")
        eff_tidx = tidx if isinstance(tidx, int) and not isinstance(tidx, bool) and tidx >= 0 else 0
        eff_ik = _clean_non_empty_str(cand.get("item_key"))
        key = (eff_tid, eff_round, eff_tidx, eff_ik)

        entry = merged.get(key)
        if entry is None:
            if len(order) >= _MAX_EXTRACT_DETAILS * 2:
                return
            entry = {
                "task_id": eff_tid,
                "round": eff_round,
                "task_index": eff_tidx,
                "item_key": eff_ik,
                "title": "",
                "total_rows": None,
                "stored_rows": None,
                "preview_rows": None,
                "has_more": None,
                "truncated": None,
                "storage_tier": "",
                "has_detail": None,
                "detail_omitted_reason": "",
                "detail_url": "",
                "export_url": "",
            }
            merged[key] = entry
            order.append(key)

        for str_key in ("title", "storage_tier", "detail_omitted_reason", "detail_url", "export_url"):
            val = cand.get(str_key)
            if not entry[str_key] and isinstance(val, str) and val.strip():
                entry[str_key] = val.strip()
        for int_key in ("total_rows", "stored_rows", "preview_rows"):
            val = cand.get(int_key)
            if entry[int_key] is None and isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                entry[int_key] = val
        for bool_key in ("has_more", "truncated"):
            val = cand.get(bool_key)
            if isinstance(val, bool):
                if entry[bool_key] is None or (entry[bool_key] is False and val is True):
                    entry[bool_key] = val
        hd = cand.get("has_detail")
        if isinstance(hd, bool):
            if entry["has_detail"] is None:
                entry["has_detail"] = hd

    def _from_meta(
        meta: Mapping[str, Any],
        *,
        task_id: str,
        round_no: int | None,
        task_index: int | None,
        fallback_title: str = "",
        preview_rows_fallback: int | None = None,
    ) -> None:
        status = str(meta.get("status") or "").strip().lower()
        explicit_hd = meta.get("has_detail") if isinstance(meta.get("has_detail"), bool) else None
        if status in _EXTRACT_FAILED_STATUSES and explicit_hd is not True:
            return
        total_rows = _to_non_negative_int_or_none(meta.get("total_rows"))
        if total_rows is None:
            total_rows = _to_non_negative_int_or_none(meta.get("row_total"))
        stored_rows = _to_non_negative_int_or_none(meta.get("stored_rows"))
        preview_rows = _to_non_negative_int_or_none(meta.get("preview_rows"))
        if preview_rows is None:
            preview_rows = _to_non_negative_int_or_none(meta.get("returned_rows"))
        if preview_rows is None and preview_rows_fallback is not None:
            preview_rows = preview_rows_fallback
        trunc = meta.get("truncated") if isinstance(meta.get("truncated"), bool) else None
        trunc_store = meta.get("truncated_for_store") if isinstance(meta.get("truncated_for_store"), bool) else None
        eff_trunc: bool | None = True if (trunc is True or trunc_store is True) else (False if (trunc is False or trunc_store is False) else None)
        explicit_hm = meta.get("has_more") if isinstance(meta.get("has_more"), bool) else None
        storage_tier = _clean_non_empty_str(meta.get("storage_tier"))
        omitted_reason = _clean_non_empty_str(meta.get("detail_omitted_reason"))
        detail_url = _clean_url_str(meta.get("detail_url"))
        export_url = _clean_url_str(meta.get("export_url"))
        eff_hd = explicit_hd
        if eff_hd is None:
            if stored_rows is not None:
                eff_hd = stored_rows > 0
            elif detail_url or export_url:
                eff_hd = True
            elif omitted_reason or storage_tier == "omitted_too_large":
                eff_hd = False
        _record({
            "task_id": task_id,
            "round": round_no,
            "task_index": task_index,
            "item_key": _clean_non_empty_str(meta.get("item_key")),
            "title": _clean_non_empty_str(meta.get("title") or meta.get("label") or meta.get("name")) or fallback_title,
            "total_rows": total_rows,
            "stored_rows": stored_rows,
            "preview_rows": preview_rows,
            "has_more": explicit_hm,
            "truncated": eff_trunc,
            "storage_tier": storage_tier,
            "has_detail": eff_hd,
            "detail_omitted_reason": omitted_reason,
            "detail_url": detail_url,
            "export_url": export_url,
        })

    def _consume_display_tables(tables: Any, *, default_rnd: int, default_idx: int | None) -> None:
        if not isinstance(tables, list):
            return
        for tbl in tables:
            if not isinstance(tbl, Mapping):
                continue
            dc = tbl.get("drilldown_context") if isinstance(tbl.get("drilldown_context"), Mapping) else {}
            item_meta = tbl.get("item_meta") if isinstance(tbl.get("item_meta"), Mapping) else None
            row_meta = tbl.get("row_meta") if isinstance(tbl.get("row_meta"), list) else None
            is_extract_table = (
                bool(dc)
                or item_meta is not None
                or row_meta is not None
                or tbl.get("route_key") == "extract_detail"
                or tbl.get("kind") == "extract_detail"
            )
            if not is_extract_table:
                continue
            tbl_tid = _clean_non_empty_str(dc.get("task_id") or tbl.get("task_id")) or top_task_id
            tbl_rnd = _to_non_negative_int_or_none(dc.get("round"))
            if tbl_rnd is None:
                tbl_rnd = _to_non_negative_int_or_none(dc.get("round_no"))
            if tbl_rnd is None:
                tbl_rnd = default_rnd
            tbl_idx = _to_non_negative_int_or_none(dc.get("task_index"))
            if tbl_idx is None:
                tbl_idx = default_idx if default_idx is not None else 0
            tbl_title = _clean_non_empty_str(tbl.get("title"))

            if item_meta is not None:
                rows_obj = tbl.get("rows")
                preview_fb = len(rows_obj) if isinstance(rows_obj, list) else None
                _from_meta(
                    item_meta,
                    task_id=tbl_tid,
                    round_no=tbl_rnd,
                    task_index=tbl_idx,
                    fallback_title=tbl_title,
                    preview_rows_fallback=preview_fb,
                )
            elif row_meta is not None:
                for rm in row_meta:
                    if not isinstance(rm, Mapping):
                        continue
                    _from_meta(
                        rm,
                        task_id=tbl_tid,
                        round_no=tbl_rnd,
                        task_index=tbl_idx,
                        fallback_title=tbl_title,
                        preview_rows_fallback=0,
                    )
            else:
                _from_meta(
                    tbl,
                    task_id=tbl_tid,
                    round_no=tbl_rnd,
                    task_index=tbl_idx,
                    fallback_title=tbl_title,
                )

    def _has_extract_url(obj: Any) -> bool:
        if not isinstance(obj, Mapping):
            return False
        for k in ("detail_url", "export_url"):
            v = obj.get(k)
            if isinstance(v, str) and "/extract_detail" in v:
                return True
        return False

    def _consume_exec_api_results(exec_results: Any, *, default_rnd: int) -> None:
        if not isinstance(exec_results, list):
            return
        for ex_idx, ex_item in enumerate(exec_results):
            if not isinstance(ex_item, Mapping):
                continue
            exec_skill = _clean_non_empty_str(ex_item.get("skill") or ex_item.get("skill_name"))
            api_results = ex_item.get("api_results")
            if not isinstance(api_results, list):
                continue
            for api_item in api_results:
                if not isinstance(api_item, Mapping) or api_item.get("success") is False:
                    continue
                api_skill = _clean_non_empty_str(api_item.get("skill_name")) or exec_skill
                api_data = api_item.get("data")
                if not isinstance(api_data, Mapping):
                    continue
                api_tid = _clean_non_empty_str(api_data.get("task_id") or api_data.get("extract_id")) or top_task_id
                groups = api_data.get("groups")
                is_extract_skill = api_skill == "data-extract"
                if isinstance(groups, list):
                    for grp in groups:
                        if not isinstance(grp, Mapping):
                            continue
                        if not is_extract_skill and not _has_extract_url(grp):
                            continue
                        g_results = grp.get("results")
                        is_raw_group = isinstance(g_results, list) and any(
                            isinstance(r, Mapping)
                            and (
                                ("data" in r and isinstance(r.get("data"), list))
                                or "row_total" in r
                                or "req_id" in r
                                or "parts" in r
                            )
                            for r in g_results
                        )
                        if is_raw_group:
                            for res in g_results:
                                if not isinstance(res, Mapping):
                                    continue
                                raw_data_list = res.get("data")
                                total_fb = (
                                    _to_non_negative_int_or_none(res.get("row_total"))
                                    if res.get("row_total") is not None
                                    else _to_non_negative_int_or_none(res.get("total_rows"))
                                )
                                if total_fb is None and isinstance(raw_data_list, list):
                                    total_fb = len(raw_data_list)
                                enriched_res = dict(res)
                                if total_fb is not None and enriched_res.get("total_rows") is None:
                                    enriched_res["total_rows"] = total_fb
                                _from_meta(
                                    enriched_res,
                                    task_id=api_tid,
                                    round_no=default_rnd,
                                    task_index=ex_idx,
                                    fallback_title=_clean_non_empty_str(grp.get("title")),
                                )
                        else:
                            preview_fb = len(g_results) if isinstance(g_results, list) else None
                            _from_meta(
                                grp,
                                task_id=api_tid,
                                round_no=default_rnd,
                                task_index=ex_idx,
                                preview_rows_fallback=preview_fb,
                            )
                elif (is_extract_skill or _has_extract_url(api_data)) and (
                    api_data.get("item_key") or _has_extract_url(api_data)
                ):
                    _from_meta(
                        api_data,
                        task_id=api_tid,
                        round_no=default_rnd,
                        task_index=ex_idx,
                    )

    _consume_display_tables(payload.get("display_tables"), default_rnd=default_round, default_idx=0)
    exec_sources: list[tuple[int, Any]] = [(default_round, payload.get("execution_results"))]
    plan_rounds = payload.get("plan_rounds")
    if isinstance(plan_rounds, list):
        for r_idx in range(len(plan_rounds) - 1, -1, -1):
            rnd = plan_rounds[r_idx]
            if not isinstance(rnd, Mapping):
                continue
            r_no = _to_non_negative_int_or_none(rnd.get("round"))
            eff_r = r_no if (r_no is not None and r_no > 0) else (r_idx + 1)
            exec_sources.append((eff_r, rnd.get("execution_results")))

    for eff_r, ex_list in exec_sources:
        if not isinstance(ex_list, list):
            continue
        for ex_idx, ex_item in enumerate(ex_list):
            if isinstance(ex_item, Mapping):
                _consume_display_tables(ex_item.get("display_tables"), default_rnd=eff_r, default_idx=ex_idx)

    for eff_r, ex_list in exec_sources:
        _consume_exec_api_results(ex_list, default_rnd=eff_r)

    raw_artifacts = payload.get("artifacts")
    if isinstance(raw_artifacts, list):
        for art in raw_artifacts:
            if not isinstance(art, Mapping):
                continue
            route_key = _clean_non_empty_str(art.get("route_key"))
            kind = _clean_non_empty_str(art.get("kind"))
            if route_key != "extract_detail" and kind != "extract_detail":
                continue
            status = str(art.get("status") or "").strip().lower()
            if status in _EXTRACT_FAILED_STATUSES:
                continue
            rp = art.get("route_params") if isinstance(art.get("route_params"), Mapping) else {}
            art_tid = _clean_non_empty_str(rp.get("task_id") or art.get("task_id")) or top_task_id
            art_rnd = _to_non_negative_int_or_none(rp.get("round"))
            if art_rnd is None:
                art_rnd = _to_non_negative_int_or_none(rp.get("round_no"))
            if art_rnd is None:
                art_rnd = default_round
            art_idx = _to_non_negative_int_or_none(rp.get("task_index"))
            if art_idx is None:
                art_idx = 0
            art_ik = _clean_non_empty_str(art.get("item_key") or rp.get("item_key"))
            total_rows = _to_non_negative_int_or_none(art.get("total_rows"))
            if total_rows is None:
                total_rows = _to_non_negative_int_or_none(art.get("row_total"))
            if total_rows is None:
                total_rows = _parse_row_count_metric(art.get("primary_metric"))
            stored_rows = _to_non_negative_int_or_none(art.get("stored_rows"))
            preview_rows = _to_non_negative_int_or_none(art.get("preview_rows"))
            if preview_rows is None:
                preview_rows = _to_non_negative_int_or_none(art.get("returned_rows"))
            detail_url = _clean_url_str(art.get("detail_url"))
            export_url = _clean_url_str(art.get("export_url"))
            omitted_reason = _clean_non_empty_str(art.get("detail_omitted_reason"))
            explicit_hd = art.get("has_detail") if isinstance(art.get("has_detail"), bool) else None
            if explicit_hd is None:
                if stored_rows is not None:
                    explicit_hd = stored_rows > 0
                elif detail_url or export_url:
                    explicit_hd = True
                elif status == "ready" and route_key == "extract_detail" and art.get("jumpable") is not False:
                    explicit_hd = True
                elif omitted_reason:
                    explicit_hd = False
            trunc_raw = art.get("truncated") if isinstance(art.get("truncated"), bool) else art.get("truncated_for_store")
            _record({
                "task_id": art_tid,
                "round": art_rnd,
                "task_index": art_idx,
                "item_key": art_ik,
                "title": _clean_non_empty_str(art.get("title") or art.get("label")),
                "total_rows": total_rows,
                "stored_rows": stored_rows,
                "preview_rows": preview_rows,
                "has_more": art.get("has_more") if isinstance(art.get("has_more"), bool) else None,
                "truncated": trunc_raw if isinstance(trunc_raw, bool) else None,
                "storage_tier": _clean_non_empty_str(art.get("storage_tier")),
                "has_detail": explicit_hd,
                "detail_omitted_reason": omitted_reason,
                "detail_url": detail_url,
                "export_url": export_url,
            })

    specific_slots = {(k[0], k[1], k[2]) for k in order if k[3] != ""}
    out: list[dict[str, Any]] = []
    for key in order:
        if key[3] == "" and (key[0], key[1], key[2]) in specific_slots:
            continue
        item = merged[key]
        total_rows = item["total_rows"]
        stored_rows = item["stored_rows"]
        preview_rows = item["preview_rows"]
        has_detail = item["has_detail"]
        omitted_reason = item["detail_omitted_reason"]

        if (
            (has_detail is False or total_rows == 0)
            and (total_rows is None or total_rows == 0)
            and not stored_rows
            and not omitted_reason
            and not item["detail_url"]
            and not item["export_url"]
        ):
            continue

        truncated = bool(item["truncated"]) or item["storage_tier"] == "truncated" or (
            total_rows is not None and stored_rows is not None and 0 < stored_rows < total_rows
        )
        has_more: bool | None = item["has_more"]
        if has_detail is False or stored_rows == 0:
            has_more = False
        elif has_more is None and total_rows is not None and preview_rows is not None:
            has_more = total_rows > preview_rows

        detail_url = item["detail_url"]
        export_url = item["export_url"]
        can_synthesize = (
            bool(item["task_id"])
            and has_detail is not False
            and stored_rows != 0
        )
        if can_synthesize and (not detail_url or not export_url):
            synth_detail, synth_export = _build_extract_detail_urls(
                item["task_id"], item["round"], item["task_index"], item["item_key"]
            )
            if not detail_url:
                detail_url = synth_detail
            if not export_url:
                export_url = synth_export

        normalized: dict[str, Any] = {
            "task_id": item["task_id"],
            "round": item["round"],
            "task_index": item["task_index"],
            "item_key": item["item_key"],
            "title": item["title"],
            "total_rows": total_rows,
            "stored_rows": stored_rows,
            "preview_rows": preview_rows,
            "has_more": has_more,
            "truncated": truncated,
            "storage_tier": item["storage_tier"],
            "has_detail": has_detail,
            "detail_omitted_reason": omitted_reason,
            "detail_url": detail_url,
            "export_url": export_url,
        }
        cleaned = {
            k: normalized[k]
            for k in _EXTRACT_DETAIL_OUTPUT_KEYS
            if normalized[k] is not None and normalized[k] != ""
        }
        out.append(cleaned)
        if len(out) >= _MAX_EXTRACT_DETAILS:
            break
    return out


def project_agent_task_payload(
    data: Mapping[str, Any],
    *,
    include_full_text: bool = False,
    exported_file: str | None = None,
    is_terminal_success: bool = False,
) -> dict[str, Any]:
    """严格白名单投影智能体任务返回体，彻底剔除 steps/tool_outputs/data_packs/raw_cards/plan 等原始大包。"""
    source: Mapping[str, Any] = (
        slim_report_text(data, include_full_text=include_full_text, exported_file=exported_file)
        if is_terminal_success
        else data
    )
    out: dict[str, Any] = {}
    for key in _AGENT_BASE_WHITELIST:
        if key in source and source[key] is not None:
            val = source[key]
            if key == "saved_to_report" and not isinstance(val, bool):
                continue
            if key == "report_id" and source.get("saved_to_report") is False:
                continue
            if key in ("error_message", "error") and isinstance(val, str):
                val = redact_secrets(val)
            out[key] = val

    if is_terminal_success:
        if "final_result" in source and source["final_result"] is not None:
            out["final_result"] = source["final_result"]
        elif "markdown" in source and source["markdown"] is not None:
            out["final_result"] = source["markdown"]
        elif "content" in source and source["content"] is not None:
            out["final_result"] = source["content"]
        for key in _AGENT_SUCCESS_EXTRA_WHITELIST:
            if key in source and source[key] is not None:
                out[key] = source[key]
        if source.get("cards_inlined") is False and isinstance(source.get("cards"), list):
            out["cards"] = source["cards"]

        screen_fields = _extract_agent_screen_fields(source)
        for key in ("picks", "pick_count", "id701"):
            if key in screen_fields:
                out[key] = screen_fields[key]

        extract_details = _extract_agent_extract_details(source)
        if extract_details:
            out["extract_details"] = extract_details
    return out


_A_SHARE_COMMON_KEYWORDS: tuple[str, ...] = (
    "收盘价", "开盘价", "最高价", "最低价", "成交量", "成交额", "换手率",
    "涨跌幅", "涨幅", "市盈率", "市净率", "市销率", "市现率",
    "pe", "pb", "ps", "roe", "roa", "eps",
    "总市值", "流通市值", "市值", "净利润", "营业收入", "营收", "每股收益", "股息率",
    "量比", "振幅", "均线", "macd", "rsi", "kdj",
)

_NOISY_CATALOG_PREFIXES: tuple[str, ...] = (
    "白银延期", "黄金延期", "招银", "期货", "现货", "伦敦", "纽约", "芝加哥",
)


def _is_a_share_common_keyword(keyword: str | None) -> bool:
    if not keyword or not keyword.strip():
        return False
    kw_lower = keyword.strip().lower()
    return any(tok in kw_lower for tok in _A_SHARE_COMMON_KEYWORDS)


def rerank_catalog_items(
    items: list[Any],
    *,
    keyword: str | None = None,
    stype: str | None = None,
) -> list[Any]:
    if not items:
        return items
    if stype and stype.strip().lower() == "macroscopic":
        return items
    has_micro = any(
        isinstance(it, Mapping) and str(it.get("stype") or "").strip().lower() == "microscopic"
        for it in items
    )
    if not has_micro and not _is_a_share_common_keyword(keyword):
        return items
    kw_clean = (keyword or "").strip().lower()

    def _sort_key(indexed: tuple[int, Any]) -> tuple[int, int, int, int]:
        idx, item = indexed
        if not isinstance(item, Mapping):
            return (3, 1, 1, idx)
        item_stype = str(item.get("stype") or "").strip().lower()
        name = str(item.get("name") or item.get("title") or "").strip()
        name_lower = name.lower()
        stype_rank = 0 if item_stype == "microscopic" else (2 if item_stype == "macroscopic" else 1)
        is_noisy = 1 if any(p in name for p in _NOISY_CATALOG_PREFIXES) else 0
        if kw_clean:
            if name_lower == kw_clean or name_lower.startswith(kw_clean):
                match_rank = 0
            elif kw_clean in name_lower:
                match_rank = 1
            else:
                match_rank = 2
        else:
            match_rank = 1
        return (stype_rank, is_noisy, match_rank, idx)

    return [item for _, item in sorted(enumerate(items), key=_sort_key)]


_RATIO_COLUMN_KEYWORDS: tuple[str, ...] = (
    "涨跌幅", "涨幅", "换手率", "乖离率", "pct_chg", "change_pct", "turnover_rate",
)
_RATIO_COLUMN_EXCLUDE_KEYWORDS: tuple[str, ...] = (
    "排名", "名次", "rank", "排序", "位次", "序号",
)


def _is_ratio_col_name(col_name: Any) -> bool:
    s = str(col_name or "").strip().lower()
    if not s:
        return False
    if any(tok in s for tok in _RATIO_COLUMN_EXCLUDE_KEYWORDS):
        return False
    return any(tok in s for tok in _RATIO_COLUMN_KEYWORDS)


def _classify_explicit_unit(raw: Any) -> str | None:
    """仅识别后端显式下发的权威单位元数据；缺失或未知单位一律返回 None，绝不按数值大小猜测。"""
    if not isinstance(raw, str):
        return None
    s = raw.strip().lower()
    if not s:
        return None
    if s in ("%", "percent", "percentage", "pct", "百分数", "百分比", "百分点"):
        return "percent"
    if s in ("decimal", "ratio", "fraction", "纯小数", "小数", "比例"):
        return "decimal"
    return None


def detect_decimal_ratio_unit_note(payload: Mapping[str, Any]) -> str | None:
    """仅当后端响应显式下发权威单位元数据（如 unit='%'/'percent' 或 'decimal'/'ratio'）时返回数值口径提示。

    严禁按数值大小（如 abs <= 1.0）启发式盲猜量纲；无显式单位元数据时一律返回 None。
    """
    if not isinstance(payload, Mapping):
        return None

    percent_cols: list[str] = []
    decimal_cols: list[str] = []
    has_percent = False
    has_decimal = False

    def _add_unit(kind: str | None, col_name: str | None = None) -> None:
        nonlocal has_percent, has_decimal
        if kind == "percent":
            has_percent = True
            if col_name and col_name not in percent_cols:
                percent_cols.append(col_name)
        elif kind == "decimal":
            has_decimal = True
            if col_name and col_name not in decimal_cols:
                decimal_cols.append(col_name)

    def _ratio_cols_in_rows(rows_obj: Any, cols_obj: Any = None) -> list[str]:
        found: list[str] = []
        if isinstance(cols_obj, list):
            for c in cols_obj:
                if isinstance(c, Mapping):
                    cn = str(c.get("name") or c.get("field") or c.get("key") or c.get("title") or "").strip()
                else:
                    cn = str(c or "").strip()
                if cn and _is_ratio_col_name(cn) and cn not in found:
                    found.append(cn)
        if isinstance(rows_obj, list):
            for row in rows_obj[:50]:
                if isinstance(row, Mapping):
                    for k in row.keys():
                        ks = str(k or "").strip()
                        if ks and _is_ratio_col_name(ks) and ks not in found:
                            found.append(ks)
                    rn = str(row.get("name") or "").strip()
                    if rn and _is_ratio_col_name(rn) and rn not in found:
                        found.append(rn)
        return found

    def _inspect_container(obj: Any, *, fallback_ratio_cols: list[str] | None = None) -> None:
        if not isinstance(obj, Mapping):
            return
        for map_key in ("column_units", "unit_map", "units"):
            um = obj.get(map_key)
            if isinstance(um, Mapping):
                for col_k, raw_u in um.items():
                    kind = _classify_explicit_unit(raw_u)
                    if kind:
                        _add_unit(kind, str(col_k or "").strip() or None)
        for list_key in ("columns", "column_meta", "schema", "fields"):
            col_list = obj.get(list_key)
            if isinstance(col_list, list):
                for item in col_list:
                    if not isinstance(item, Mapping):
                        continue
                    kind = _classify_explicit_unit(
                        item.get("unit") or item.get("value_unit") or item.get("unit_type")
                    )
                    if kind:
                        cn = str(
                            item.get("name")
                            or item.get("field")
                            or item.get("key")
                            or item.get("title")
                            or ""
                        ).strip()
                        _add_unit(kind, cn or None)
        for direct_key in ("unit", "value_unit", "ratio_unit", "unit_type"):
            kind = _classify_explicit_unit(obj.get(direct_key))
            if kind:
                if fallback_ratio_cols:
                    for rc in fallback_ratio_cols:
                        _add_unit(kind, rc)
                else:
                    _add_unit(kind, None)

    def _inspect_rows(rows_obj: Any, cols_obj: Any = None) -> None:
        if not isinstance(rows_obj, list):
            return
        col_names: list[str] = []
        if isinstance(cols_obj, list):
            for c in cols_obj:
                if isinstance(c, Mapping):
                    col_names.append(str(c.get("name") or c.get("field") or c.get("key") or c.get("title") or "").strip())
                else:
                    col_names.append(str(c or "").strip())
        col_idx_map = {c.lower(): i for i, c in enumerate(col_names) if c}
        name_idx = col_idx_map.get("name")
        unit_idx = (
            col_idx_map.get("unit")
            if "unit" in col_idx_map
            else (
                col_idx_map.get("value_unit")
                if "value_unit" in col_idx_map
                else col_idx_map.get("unit_type")
            )
        )
        for row in rows_obj[:50]:
            if isinstance(row, Mapping):
                kind = _classify_explicit_unit(
                    row.get("unit") or row.get("value_unit") or row.get("unit_type")
                )
                if kind:
                    row_ratio_cols = [str(k).strip() for k in row.keys() if _is_ratio_col_name(k)]
                    if row_ratio_cols:
                        for rc in row_ratio_cols:
                            _add_unit(kind, rc)
                    else:
                        rn = str(row.get("name") or "").strip()
                        if rn and ("value" in row or _is_ratio_col_name(rn)):
                            _add_unit(kind, rn)
                        else:
                            _add_unit(kind, None)
            elif isinstance(row, (list, tuple)) and unit_idx is not None and unit_idx < len(row):
                kind = _classify_explicit_unit(row[unit_idx])
                if kind:
                    col_ratios = [c for c in col_names if _is_ratio_col_name(c)]
                    if col_ratios:
                        for rc in col_ratios:
                            _add_unit(kind, rc)
                    else:
                        rn = (
                            str(row[name_idx] or "").strip()
                            if name_idx is not None and name_idx < len(row)
                            else ""
                        )
                        if rn and ("value" in col_idx_map or _is_ratio_col_name(rn)):
                            _add_unit(kind, rn)
                        else:
                            _add_unit(kind, None)

    nested_data = payload.get("data") if isinstance(payload.get("data"), Mapping) else None
    raw_groups = payload.get("groups")
    if not isinstance(raw_groups, list) and isinstance(nested_data, Mapping):
        raw_groups = nested_data.get("groups")

    top_rows = payload.get("rows")
    top_cols = payload.get("columns")
    if not isinstance(top_rows, list) and isinstance(nested_data, Mapping):
        top_rows = nested_data.get("rows")
        top_cols = nested_data.get("columns")

    all_ratio_cols = _ratio_cols_in_rows(top_rows, top_cols)
    if isinstance(raw_groups, list):
        for g in raw_groups:
            if not isinstance(g, Mapping):
                continue
            g_rows = g.get("results") if isinstance(g.get("results"), list) else g.get("rows")
            for rc in _ratio_cols_in_rows(g_rows, g.get("columns")):
                if rc not in all_ratio_cols:
                    all_ratio_cols.append(rc)

    for container in (
        payload,
        nested_data,
        payload.get("meta"),
        nested_data.get("meta") if isinstance(nested_data, Mapping) else None,
    ):
        _inspect_container(container, fallback_ratio_cols=all_ratio_cols)

    if isinstance(raw_groups, list):
        for g in raw_groups:
            if not isinstance(g, Mapping):
                continue
            g_rows = g.get("results") if isinstance(g.get("results"), list) else g.get("rows")
            g_cols = g.get("columns")
            g_ratio_cols = _ratio_cols_in_rows(g_rows, g_cols) or all_ratio_cols
            _inspect_container(g, fallback_ratio_cols=g_ratio_cols)
            _inspect_container(g.get("meta"), fallback_ratio_cols=g_ratio_cols)
            _inspect_rows(g_rows, g_cols)

    _inspect_rows(top_rows, top_cols)

    if not has_percent and not has_decimal:
        return None

    clauses: list[str] = []
    if has_percent:
        if percent_cols:
            cols_text = "、".join(percent_cols[:4])
            clauses.append(
                f"{cols_text} 列为百分数表示（如 0.9868 即 +0.9868%，勿再乘 100），原始数值保持不变"
            )
        else:
            clauses.append(
                "返回数值已为百分数表示（如 0.9868 即 +0.9868%，勿再乘 100），原始数值保持不变"
            )
    if has_decimal:
        if decimal_cols:
            cols_text = "、".join(decimal_cols[:4])
            clauses.append(
                f"{cols_text} 列为纯小数表示（例如 0.1 = 10%、0.05 = 5%），原始数值保持不变，解读或展示时请按百分比换算"
            )
        else:
            clauses.append(
                "返回数值为纯小数表示（例如 0.1 = 10%、0.05 = 5%），原始数值保持不变，解读或展示时请按百分比换算"
            )
    return f"数值口径提示：{'；'.join(clauses)}。"


def _is_idempotent_replayed(data: Mapping[str, Any], billing: Mapping[str, Any]) -> bool:
    if data.get("idempotent_replayed") is True or billing.get("idempotent_replayed") is True:
        return True
    meta = data.get("meta")
    return isinstance(meta, Mapping) and meta.get("idempotent_replayed") is True


def _to_non_negative_int_or_none(val: Any) -> int | None:
    parsed = _to_int_or_none(val)
    if parsed is None or parsed < 0:
        return None
    return parsed


def is_cache_hit_payload(data: Mapping[str, Any] | None) -> bool:
    if not isinstance(data, Mapping):
        return False
    if data.get("cache_hit") is True:
        return True
    for nested_key in ("billing", "quota_consumed", "meta"):
        nested = data.get(nested_key)
        if isinstance(nested, Mapping) and nested.get("cache_hit") is True:
            return True
    return False


def _pick_quota_int(data: Mapping[str, Any] | None, *keys: str) -> int | None:
    if not isinstance(data, Mapping):
        return None
    billing = data.get("billing") if isinstance(data.get("billing"), Mapping) else {}
    raw_qc = data.get("quota_consumed")
    qc = raw_qc if isinstance(raw_qc, Mapping) else {}
    meta = data.get("meta") if isinstance(data.get("meta"), Mapping) else {}
    for container in (billing, qc, meta, data):
        for key in keys:
            parsed = _to_int_or_none(container.get(key))
            if parsed is not None:
                return parsed
    return None


def build_quota_summary(
    data: Mapping[str, Any] | None = None,
    billing: Mapping[str, Any] | None = None,
    *,
    mode: str = "free",
    is_status_query: bool = False,
) -> dict[str, Any]:
    """构建统一的算力预占/释放/实扣三元组（reserved / released / actual）。"""
    payload: Mapping[str, Any] = data if isinstance(data, Mapping) else {}
    bill: Mapping[str, Any] = billing if isinstance(billing, Mapping) else {}

    cache_hit = is_cache_hit_payload(payload)
    replayed = _is_idempotent_replayed(payload, bill)
    raw_reserved = _to_non_negative_int_or_none(_pick_quota_int(payload, "reserved", "quota_reserved"))
    raw_released = _to_non_negative_int_or_none(
        _pick_quota_int(payload, "released", "quota_released", "refunded")
    )
    raw_actual = _to_non_negative_int_or_none(
        bill.get("total_quota")
        if bill.get("total_quota") is not None
        else _pick_quota_int(
            payload,
            "actual",
            "compute_quota_charged",
            "quota_charged",
            "quota_cost",
            "total_quota",
            "amount",
        )
    )
    if raw_actual is None:
        raw_qc = payload.get("quota_consumed")
        if not isinstance(raw_qc, Mapping):
            raw_actual = _to_non_negative_int_or_none(raw_qc)

    raw_balance = _to_non_negative_int_or_none(
        bill.get("balance_after")
        if bill.get("balance_after") is not None
        else _pick_quota_int(payload, "balance_after", "remaining", "remaining_quota")
    )

    if mode == "free":
        return {
            "reserved": 0,
            "released": 0,
            "actual": 0,
            "status": "free",
            "cache_hit": False,
            "balance_after": None,
        }

    if mode == "reserved_pending":
        return {
            "reserved": raw_reserved,
            "released": 0,
            "actual": None,
            "status": "reserved_pending",
            "cache_hit": False,
            "balance_after": None,
        }

    if mode == "refunded":
        released = raw_released if raw_released is not None else raw_reserved
        return {
            "reserved": raw_reserved,
            "released": released,
            "actual": 0,
            "status": "refunded",
            "cache_hit": False,
            "balance_after": raw_balance,
        }

    if replayed and not is_status_query:
        return {
            "reserved": 0,
            "released": 0,
            "actual": 0,
            "status": "idempotent_replay",
            "cache_hit": False,
            "balance_after": raw_balance,
        }

    if cache_hit and (raw_actual is None or raw_actual == 0):
        return {
            "reserved": 0,
            "released": 0,
            "actual": 0,
            "status": "cache_hit",
            "cache_hit": True,
            "balance_after": None,
        }

    if mode == "historical" or is_status_query:
        out_hist: dict[str, Any] = {
            "reserved": 0,
            "released": 0,
            "actual": 0,
            "status": "historical_settled" if raw_actual is not None else "historical_unknown",
            "cache_hit": False,
            "balance_after": raw_balance,
        }
        if raw_actual is not None:
            out_hist["historical_actual"] = raw_actual
        return out_hist

    if raw_actual is None:
        return {
            "reserved": raw_reserved,
            "released": raw_released,
            "actual": None,
            "status": "historical_unknown",
            "cache_hit": False,
            "balance_after": raw_balance,
        }
    reserved = raw_reserved if raw_reserved is not None else raw_actual
    released = raw_released if raw_released is not None else max(reserved - raw_actual, 0)
    return {
        "reserved": reserved,
        "released": released,
        "actual": raw_actual,
        "status": "settled",
        "cache_hit": False,
        "balance_after": raw_balance,
    }


def _format_icir_billing_output(billing: Mapping[str, Any]) -> dict[str, Any]:
    if billing.get("total_quota") is not None:
        return dict(billing)
    compact = {k: v for k, v in billing.items() if v is not None}
    compact["note"] = "服务端终态未附带扣费明细，实际扣费可免费执行 balance（get_quota_balance）核对。"
    return compact


def _normalize_stock_code_variants(raw: Any) -> tuple[str, str]:
    s = str(raw or "").strip().upper()
    if not s:
        return "", ""
    core = s.split(".", 1)[0] if "." in s else s
    for prefix in ("SH", "SZ", "BJ"):
        if core.startswith(prefix) and len(core) > len(prefix) and core[len(prefix):].isdigit():
            core = core[len(prefix):]
            break
    return s, core


def extract_missing_codes_info(
    data: Mapping[str, Any],
    requested_codes: list[str] | None = None,
) -> dict[str, Any] | None:
    if not isinstance(data, Mapping):
        return None
    missing_codes: list[str] = []
    seen_missing: set[str] = set()
    req_count: int | None = None
    ret_count: int | None = None

    def _collect_from_container(obj: Any) -> None:
        nonlocal req_count, ret_count
        if not isinstance(obj, Mapping):
            return
        raw_mc = obj.get("missing_codes")
        if isinstance(raw_mc, list):
            for c in raw_mc:
                cs = str(c or "").strip()
                if cs and cs not in seen_missing:
                    seen_missing.add(cs)
                    missing_codes.append(cs)
        if req_count is None:
            rc = _to_int_or_none(obj.get("requested_code_count"))
            if rc is not None:
                req_count = rc
        if ret_count is None:
            rtc = _to_int_or_none(obj.get("returned_code_count"))
            if rtc is not None:
                ret_count = rtc

    _collect_from_container(data)
    _collect_from_container(data.get("meta"))
    nested_data = data.get("data") if isinstance(data.get("data"), Mapping) else None
    if nested_data is not None:
        _collect_from_container(nested_data)
        _collect_from_container(nested_data.get("meta"))

    raw_groups = data.get("groups")
    if not isinstance(raw_groups, list) and nested_data is not None:
        raw_groups = nested_data.get("groups")
    if isinstance(raw_groups, list):
        for g in raw_groups:
            if isinstance(g, Mapping):
                _collect_from_container(g)
                _collect_from_container(g.get("meta"))

    if not missing_codes and requested_codes:
        unique_req: list[str] = []
        seen_req: set[str] = set()
        for c in requested_codes:
            cs = str(c or "").strip()
            full_u, _ = _normalize_stock_code_variants(cs)
            if cs and full_u not in seen_req:
                seen_req.add(full_u)
                unique_req.append(cs)
        if unique_req:
            returned_full: set[str] = set()
            returned_core: set[str] = set()

            def _add_returned(val: Any) -> None:
                fu, co = _normalize_stock_code_variants(val)
                if fu:
                    returned_full.add(fu)
                if co:
                    returned_core.add(co)

            rows = data.get("rows")
            columns = data.get("columns") if isinstance(data.get("columns"), list) else None
            if isinstance(rows, list):
                code_col_idx: int | None = None
                if columns:
                    for idx, col in enumerate(columns):
                        if str(col or "").strip().lower() in ("code", "stock_code", "symbol", "ts_code", "证券代码", "股票代码"):
                            code_col_idx = idx
                            break
                for row in rows:
                    if isinstance(row, Mapping):
                        for ck in ("code", "stock_code", "symbol", "ts_code", "证券代码", "股票代码"):
                            if row.get(ck):
                                _add_returned(row.get(ck))
                                break
                    elif isinstance(row, (list, tuple)) and code_col_idx is not None and code_col_idx < len(row):
                        _add_returned(row[code_col_idx])

            for orig in unique_req:
                fu, co = _normalize_stock_code_variants(orig)
                if fu not in returned_full and co not in returned_core:
                    missing_codes.append(orig)
            if missing_codes:
                req_count = len(unique_req)
                ret_count = len(unique_req) - len(missing_codes)

    if not missing_codes:
        return None
    if req_count is None and requested_codes:
        req_count = len({str(c or "").strip().upper() for c in requested_codes if str(c or "").strip()})
    if ret_count is None and req_count is not None:
        ret_count = max(0, req_count - len(missing_codes))
    return {"requested_count": req_count, "returned_count": ret_count, "missing_codes": missing_codes}


def format_missing_codes_note(info: Mapping[str, Any]) -> str:
    missing = info.get("missing_codes") if isinstance(info.get("missing_codes"), list) else []
    if not missing:
        return ""
    preview = ", ".join(str(c) for c in missing[:10])
    if len(missing) > 10:
        preview = f"{preview} 等共 {len(missing)} 只"
    req_cnt = info.get("requested_count")
    ret_cnt = info.get("returned_count")
    count_prefix = f"请求 {req_cnt} 只、返回 {ret_cnt} 只、" if req_cnt is not None and ret_cnt is not None else ""
    return (
        f"{count_prefix}缺失：[{preview}]"
        "（当前因子/行情主要覆盖沪深 A 股，北交所 .BJ/8/4/920 或停牌标的可能无数据）"
    )


def _summarize_query_data(
    data: Mapping[str, Any],
    billing: Mapping[str, Any],
    *,
    unit_note: str | None = None,
    requested_codes: list[str] | None = None,
    missing_codes_info: Mapping[str, Any] | None = None,
    stocks: list[Mapping[str, Any]] | None = None,
) -> str:
    rows = data.get("rows") if isinstance(data.get("rows"), list) else []
    failed = data.get("failed") if isinstance(data.get("failed"), list) else []
    missing = data.get("missing") if isinstance(data.get("missing"), list) else []
    cost = billing.get("total_quota")
    bal = billing.get("balance_after")
    is_cache = is_cache_hit_payload(data) and (cost is None or cost == 0)
    if is_cache:
        bal = None
    bal_part = f"，扣后余额 {bal}" if bal is not None else ""
    replay_part = "（幂等重放，未重复扣费）" if _is_idempotent_replayed(data, billing) else ""
    clean_unit_note = str(unit_note or "").strip().rstrip("。 \t\r\n")
    unit_part = f"；{clean_unit_note}" if clean_unit_note else ""
    stocks_note = format_stocks_note(stocks or [])
    stocks_part = f"；{stocks_note}" if stocks_note else ""
    mc_info = (
        missing_codes_info
        if missing_codes_info is not None
        else extract_missing_codes_info(data, requested_codes=requested_codes)
    )
    mc_note = format_missing_codes_note(mc_info) if mc_info else ""
    bad_ids = [str(f.get("id") or "").strip() for f in failed if isinstance(f, Mapping) and f.get("id")]

    if len(rows) == 0:
        if bad_ids:
            kw_hint = _suggest_catalog_keyword(bad_ids)
            bad_str = "、".join(bad_ids)
            if cost is None or cost == 0:
                return f"无可用数据：没有找到指标 {bad_str}，返回 0 行，本次扣 0 算力{bal_part}{replay_part}，可运行 list-catalog --keyword {kw_hint} 查询真实 ID。"
            return f"无可用数据：指标 {bad_str} 查询失败，返回 0 行，本次实扣 {cost} 算力{bal_part}{replay_part}，可运行 list-catalog --keyword {kw_hint} 查询真实 ID。"
        mc_part = f"；{mc_note}" if mc_note else ""
        if cost is not None and cost > 0:
            return f"无可用数据（0 行，如非交易日或停牌），本次实扣 {cost} 算力{bal_part}{replay_part}{mc_part}。"
        return f"无可用数据（0 行，扣 0 算力{bal_part}）{replay_part}{mc_part}。"

    cost_part = "，命中缓存，本次扣 0 算力" if is_cache else (f"，本次扣 {cost} 算力" if cost is not None else "")
    trunc_part = (
        f"（共 {data.get('total_rows')} 行，已预览前 {data.get('returned_rows')} 行）"
        if data.get("truncated")
        else ""
    )
    if failed or missing or mc_note:
        parts: list[str] = []
        if bad_ids:
            parts.append(f"失败项：{'、'.join(bad_ids)}")
        miss_ids = [str(m.get("id") or m.get("name") or "").strip() for m in missing if isinstance(m, Mapping)]
        miss_ids = [m for m in miss_ids if m]
        if miss_ids:
            parts.append(f"缺失项：{'、'.join(miss_ids)}")
        if mc_note:
            parts.append(mc_note)
        summary = f"部分完成：返回 {len(rows)} 行{trunc_part}（{'；'.join(parts)}）{cost_part}{bal_part}{replay_part}{stocks_part}。"
        summary = append_actual_date_to_summary(summary, data)
        return f"{summary[:-1]}{unit_part}。" if (unit_part and summary.endswith("。")) else f"{summary}{unit_part}"
    summary = f"完整完成：返回 {len(rows)} 行{trunc_part}{cost_part}{bal_part}{replay_part}{stocks_part}。"
    summary = append_actual_date_to_summary(summary, data)
    return f"{summary[:-1]}{unit_part}。" if (unit_part and summary.endswith("。")) else f"{summary}{unit_part}"


_DATE_SEP_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:$|[\sT])")
_DATE_COMPACT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_DATE_RANGE_KEY_PAIRS: tuple[tuple[str, str], ...] = (
    ("actual_start_time", "actual_end_time"),
    ("actual_start_date", "actual_end_date"),
    ("start_time", "end_time"),
    ("start_date", "end_date"),
    ("begin_date", "end_date"),
    ("from_date", "to_date"),
)
_SINGLE_DATE_KEYS: tuple[str, ...] = (
    "actual_date",
    "actual_trade_date",
    "target_date",
    "trade_date",
    "data_date",
    "date",
    "日期",
    "交易日期",
    "数据日期",
)
_FALLBACK_DATE_KEYS: tuple[str, ...] = (
    "as_of_date",
)


def _normalize_date_str(val: Any) -> str | None:
    """将真实返回的日期值严格校验并归一化为 YYYY-MM-DD；非法或缺失返回 None，绝不臆造。"""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        raw = str(val)
    elif isinstance(val, str):
        raw = val.strip()
    else:
        return None
    if not raw:
        return None

    m = _DATE_SEP_RE.match(raw) or _DATE_COMPACT_RE.match(raw)
    if not m:
        return None
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1900 <= year <= 2100):
        return None
    try:
        dt = datetime.date(year, month, day)
    except ValueError:
        return None
    return dt.isoformat()


def _extract_date_range_from_mapping(
    obj: Any,
    *,
    include_fallback: bool = False,
) -> tuple[str, str] | None:
    if not isinstance(obj, Mapping):
        return None
    if not include_fallback:
        for start_key, end_key in _DATE_RANGE_KEY_PAIRS:
            s = _normalize_date_str(obj.get(start_key))
            e = _normalize_date_str(obj.get(end_key))
            if s and e:
                return (s, e) if s <= e else (e, s)
            if s:
                return (s, s)
            if e:
                return (e, e)
        for key in _SINGLE_DATE_KEYS:
            d = _normalize_date_str(obj.get(key))
            if d:
                return (d, d)
        return None
    for key in _FALLBACK_DATE_KEYS:
        d = _normalize_date_str(obj.get(key))
        if d:
            return (d, d)
    return None


_SUMMARY_SINGLE_DATE_BARE_RE = re.compile(r"(数据日期：\d{4}-\d{2}-\d{2})(?![（(])")


def _normalize_data_time_label(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    while (s.startswith("（") and s.endswith("）")) or (s.startswith("(") and s.endswith(")")):
        s = s[1:-1].strip()
    if not s:
        return None
    low = s.lower()
    if low in ("15:00", "15:00收盘", "15:00 收盘", "收盘", "close", "eod", "daily_close"):
        return "15:00 收盘"
    return s


def _is_truthy_flag(val: Any) -> bool:
    if val is True:
        return True
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes")
    return False


def _is_explicit_false_flag(val: Any) -> bool:
    if val is False:
        return True
    if isinstance(val, str):
        return val.strip().lower() in ("false", "0", "no")
    return False


def _extract_data_time_qualifier(payload: Mapping[str, Any]) -> str | None:
    """从后端响应的顶层 / data / meta / groups 提取日频收盘或显式时点标识（如 15:00 收盘）。"""
    if not isinstance(payload, Mapping):
        return None
    nested_data = payload.get("data") if isinstance(payload.get("data"), Mapping) else None
    containers: list[Any] = [
        payload,
        nested_data,
        payload.get("meta"),
        nested_data.get("meta") if isinstance(nested_data, Mapping) else None,
    ]
    raw_groups = payload.get("groups")
    if not isinstance(raw_groups, list) and isinstance(nested_data, Mapping):
        raw_groups = nested_data.get("groups")
    if isinstance(raw_groups, list):
        for g in raw_groups:
            if isinstance(g, Mapping):
                containers.append(g)
                containers.append(g.get("meta"))

    for c in containers:
        if not isinstance(c, Mapping):
            continue
        label = _normalize_data_time_label(c.get("data_time_label"))
        if label:
            return label

    has_explicit_not_close = False
    for c in containers:
        if not isinstance(c, Mapping):
            continue
        aoc = c.get("as_of_close")
        if _is_truthy_flag(aoc):
            return "15:00 收盘"
        if _is_explicit_false_flag(aoc):
            has_explicit_not_close = True
    if has_explicit_not_close:
        return None

    for c in containers:
        if not isinstance(c, Mapping):
            continue
        pt = c.get("period_type")
        if isinstance(pt, str) and pt.strip().upper() == "SINGLE_PERIOD":
            return "15:00 收盘"
    return None


def _format_date_range_label(lo: str, hi: str, *, time_qualifier: str | None = None) -> str:
    if lo == hi:
        return f"数据日期：{lo}（{time_qualifier}）" if time_qualifier else f"数据日期：{lo}"
    return f"数据区间：{lo} ~ {hi}"


def extract_actual_date_label(payload: Mapping[str, Any]) -> str | None:
    """从后端真实返回体中稳健提取实际数据日期/区间标签（缺失返回 None，绝不猜测或编造）。

    优先级：
    1. 明确实际日期/区间字段（actual_*/start_time/end_time/start_date/end_date/target_date/trade_date/data_date/date），
       依次检索顶层、data、meta、groups 及 groups[].results[]；
    2. 仅当上述实际日期字段全部缺失时，回退至后端返回的 as_of_date（避免顶层基准日遮盖嵌套实际日期）。
    - 单日：返回 `数据日期：YYYY-MM-DD`；若带日频收盘或显式时点标识，返回 `数据日期：YYYY-MM-DD（15:00 收盘）`（或对应时点文案）
    - 区间：返回 `数据区间：YYYY-MM-DD ~ YYYY-MM-DD`
    """
    if not isinstance(payload, Mapping):
        return None

    time_qualifier = _extract_data_time_qualifier(payload)
    nested_data = payload.get("data") if isinstance(payload.get("data"), Mapping) else None
    candidates: list[Any] = [
        payload,
        nested_data,
        payload.get("meta"),
        nested_data.get("meta") if isinstance(nested_data, Mapping) else None,
    ]
    raw_groups = payload.get("groups")
    if not isinstance(raw_groups, list) and isinstance(nested_data, Mapping):
        raw_groups = nested_data.get("groups")

    for use_fallback in (False, True):
        for container in candidates:
            found = _extract_date_range_from_mapping(container, include_fallback=use_fallback)
            if found is not None:
                return _format_date_range_label(found[0], found[1], time_qualifier=time_qualifier)

        if isinstance(raw_groups, list):
            group_ranges: list[tuple[str, str]] = []
            for g in raw_groups:
                if not isinstance(g, Mapping):
                    continue
                gr = (
                    _extract_date_range_from_mapping(g, include_fallback=use_fallback)
                    or _extract_date_range_from_mapping(g.get("meta"), include_fallback=use_fallback)
                )
                if gr is not None:
                    group_ranges.append(gr)
            if group_ranges:
                lo = min(r[0] for r in group_ranges)
                hi = max(r[1] for r in group_ranges)
                return _format_date_range_label(lo, hi, time_qualifier=time_qualifier)

            row_ranges: list[tuple[str, str]] = []
            for g in raw_groups:
                if not isinstance(g, Mapping):
                    continue
                results = g.get("results") if isinstance(g.get("results"), list) else g.get("rows")
                if not isinstance(results, list):
                    continue
                for row in results:
                    if not isinstance(row, Mapping):
                        continue
                    rr = (
                        _extract_date_range_from_mapping(row, include_fallback=use_fallback)
                        or _extract_date_range_from_mapping(row.get("meta"), include_fallback=use_fallback)
                    )
                    if rr is not None:
                        row_ranges.append(rr)
            if row_ranges:
                lo = min(r[0] for r in row_ranges)
                hi = max(r[1] for r in row_ranges)
                return _format_date_range_label(lo, hi, time_qualifier=time_qualifier)

        raw_rows = payload.get("rows")
        raw_cols = payload.get("columns")
        if not isinstance(raw_rows, list) and isinstance(nested_data, Mapping):
            raw_rows = nested_data.get("rows")
            raw_cols = nested_data.get("columns")
        if isinstance(raw_rows, list):
            top_row_ranges: list[tuple[str, str]] = []
            date_col_indices: list[int] = []
            if isinstance(raw_cols, list):
                key_set = set(_FALLBACK_DATE_KEYS if use_fallback else _SINGLE_DATE_KEYS)
                for idx, col_name in enumerate(raw_cols):
                    if str(col_name or "").strip() in key_set:
                        date_col_indices.append(idx)
            for row in raw_rows:
                if isinstance(row, Mapping):
                    rr = (
                        _extract_date_range_from_mapping(row, include_fallback=use_fallback)
                        or _extract_date_range_from_mapping(row.get("meta"), include_fallback=use_fallback)
                    )
                    if rr is not None:
                        top_row_ranges.append(rr)
                elif isinstance(row, (list, tuple)) and date_col_indices:
                    for idx in date_col_indices:
                        if idx < len(row):
                            d = _normalize_date_str(row[idx])
                            if d:
                                top_row_ranges.append((d, d))
                                break
            if top_row_ranges:
                lo = min(r[0] for r in top_row_ranges)
                hi = max(r[1] for r in top_row_ranges)
                return _format_date_range_label(lo, hi, time_qualifier=time_qualifier)

    return None


def append_actual_date_to_summary(summary: str, payload: Mapping[str, Any]) -> str:
    """将后端实际数据日期/区间显式追加到 status_summary（已有同类文本或括号时点时不重复拼接）。"""
    if "数据日期：" in summary:
        time_qualifier = _extract_data_time_qualifier(payload)
        if time_qualifier and _SUMMARY_SINGLE_DATE_BARE_RE.search(summary):
            return _SUMMARY_SINGLE_DATE_BARE_RE.sub(rf"\1（{time_qualifier}）", summary, count=1)
        return summary
    if "数据区间：" in summary:
        return summary
    date_label = extract_actual_date_label(payload)
    if not date_label:
        return summary
    if date_label in summary:
        return summary
    if summary.endswith("。"):
        return f"{summary[:-1]}，{date_label}。"
    return f"{summary}，{date_label}"


def _summarize_extract_data(
    data: Mapping[str, Any],
    billing: Mapping[str, Any],
    *,
    unit_note: str | None = None,
) -> str:
    groups = data.get("groups") if isinstance(data.get("groups"), list) else []
    meta = data.get("meta") if isinstance(data.get("meta"), Mapping) else {}
    partial_errors = meta.get("partial_errors") if isinstance(meta.get("partial_errors"), list) else []
    extract_id = str(data.get("extract_id") or data.get("task_id") or "").strip()

    shown_rows = 0
    total_rows = 0
    any_group_truncated = False
    total_groups = 0
    failed_group_count = 0
    failed_group_titles: list[str] = []
    partial_group_titles: list[str] = []
    failed_statuses = {"error", "failed", "timeout", "not_ready"}
    for g in groups:
        if not isinstance(g, Mapping):
            continue
        total_groups += 1
        g_status = str(g.get("status") or "").strip().lower()
        g_title = str(g.get("title") or g.get("item_key") or "未知项").strip() or "未知项"
        if g_status in failed_statuses:
            failed_group_count += 1
            if g_title not in failed_group_titles:
                failed_group_titles.append(g_title)
            continue
        if g_status == "partial" and g_title not in partial_group_titles:
            partial_group_titles.append(g_title)
        res_list = g.get("results") if isinstance(g.get("results"), list) else []
        g_shown = g.get("returned_rows")
        g_shown_int = g_shown if isinstance(g_shown, int) and not isinstance(g_shown, bool) and g_shown >= 0 else len(res_list)
        g_total = g.get("total_rows")
        g_total_int = g_total if isinstance(g_total, int) and not isinstance(g_total, bool) and g_total >= 0 else g_shown_int
        shown_rows += g_shown_int
        total_rows += max(g_total_int, g_shown_int)
        if g.get("truncated") is True or g.get("has_more") is True or g_total_int > g_shown_int:
            any_group_truncated = True

    succeeded_group_count = max(0, total_groups - failed_group_count)
    err_titles: list[str] = []
    for e in partial_errors:
        if not isinstance(e, Mapping):
            continue
        et = str(e.get("title") or e.get("item_key") or "未知项").strip() or "未知项"
        if et not in err_titles:
            err_titles.append(et)
    for ft in failed_group_titles:
        if ft not in err_titles:
            err_titles.append(ft)
    has_incomplete_flag = data.get("has_incomplete_data") is True
    incomplete_reason = str(data.get("incomplete_reason") or "").strip()

    top_total = data.get("total_rows")
    if isinstance(top_total, int) and not isinstance(top_total, bool) and top_total > total_rows:
        total_rows = top_total

    is_paginated = bool(data.get("truncated")) or bool(data.get("has_more")) or any_group_truncated or (total_rows > shown_rows)
    remaining_rows = max(0, total_rows - shown_rows)

    cost = billing.get("total_quota")
    bal = billing.get("balance_after")
    is_cache = is_cache_hit_payload(data) and (cost is None or cost == 0)
    if is_cache:
        bal = None
    cost_part = "，命中缓存，本次扣 0 算力" if is_cache else (f"，本次扣 {cost} 算力" if cost is not None else "")
    bal_part = f"，扣后余额 {bal}" if bal is not None else ""
    replay_part = "（幂等重放，未重复扣费）" if _is_idempotent_replayed(data, billing) else ""
    ref_part = f"（extract_id={extract_id}，可用 get-extract-detail 免费分页回读）" if extract_id else ""
    clean_unit_note = str(unit_note or "").strip().rstrip("。 \t\r\n")
    unit_part = f"；{clean_unit_note}" if clean_unit_note else ""
    mc_info = extract_missing_codes_info(data)
    mc_note = format_missing_codes_note(mc_info) if mc_info else ""

    top_status = str(data.get("status") or meta.get("status") or "").strip().lower()
    raw_http_status = data.get("http_status") if data.get("http_status") is not None else data.get("status_code")
    if raw_http_status is None:
        raw_http_status = meta.get("http_status") if meta.get("http_status") is not None else meta.get("status_code")
    is_http_err = (
        isinstance(raw_http_status, int)
        and not isinstance(raw_http_status, bool)
        and raw_http_status >= 400
    )
    raw_code = data.get("code")
    is_code_err = (
        isinstance(raw_code, int)
        and not isinstance(raw_code, bool)
        and raw_code >= 400
    )
    is_error_empty = (
        top_status in (failed_statuses | {"unsupported"})
        or is_http_err
        or is_code_err
        or failed_group_count > 0
        or bool(err_titles)
        or bool(data.get("error"))
        or bool(data.get("error_message"))
    )

    if shown_rows == 0 and total_rows == 0:
        effective_ref = "" if is_error_empty else ref_part
        mc_part = f"；{mc_note}" if mc_note else ""
        if cost is not None and cost > 0:
            summary = f"无可用数据（0 行），本次实扣 {cost} 算力{bal_part}{replay_part}{effective_ref}{mc_part}。"
        else:
            summary = f"无可用数据（0 行，扣 0 算力{bal_part}）{replay_part}{effective_ref}{mc_part}。"
        if is_error_empty:
            return summary
        return append_actual_date_to_summary(summary, data)

    if err_titles or partial_group_titles or mc_note or has_incomplete_flag or incomplete_reason:
        notes: list[str] = []
        if err_titles:
            notes.append(f"失败项：{'、'.join(err_titles)}")
        if partial_group_titles:
            extra_partial = [pt for pt in partial_group_titles if pt not in err_titles]
            if extra_partial:
                notes.append(f"部分缺失项：{'、'.join(extra_partial)}")
        if incomplete_reason and not err_titles and not partial_group_titles:
            notes.append(incomplete_reason)
        if mc_note:
            notes.append(mc_note)
        if is_paginated:
            if remaining_rows > 0:
                notes.append(f"共 {total_rows} 条，当前展示前 {shown_rows} 条，可免费调用 get-extract-detail 查看剩余 {remaining_rows} 条")
            else:
                notes.append("存在分页截断，可免费调用 get-extract-detail 分页拉取全量")
        group_desc = (
            f"成功 {succeeded_group_count}/{total_groups} 组共 {shown_rows} 行"
            if failed_group_count > 0
            else f"返回 {total_groups} 组共 {shown_rows} 行"
        )
        note_clause = f"（{'；'.join(notes)}）" if notes else ""
        summary = f"部分完成：{group_desc}{note_clause}{cost_part}{bal_part}{replay_part}{ref_part}。"
        summary = append_actual_date_to_summary(summary, data)
        return f"{summary[:-1]}{unit_part}。" if (unit_part and summary.endswith("。")) else f"{summary}{unit_part}"

    if is_paginated:
        if remaining_rows > 0:
            summary = (
                f"已完成：共 {total_rows} 条，当前展示前 {shown_rows} 条，"
                f"可免费调用 get-extract-detail 查看剩余 {remaining_rows} 条"
                f"{cost_part}{bal_part}{replay_part}{ref_part}。"
            )
        else:
            summary = (
                f"已完成：当前展示前 {shown_rows} 条，存在更多数据，"
                f"可免费调用 get-extract-detail 分页查看"
                f"{cost_part}{bal_part}{replay_part}{ref_part}。"
            )
        summary = append_actual_date_to_summary(summary, data)
        return f"{summary[:-1]}{unit_part}。" if (unit_part and summary.endswith("。")) else f"{summary}{unit_part}"

    summary = f"完整完成：返回 {len(groups)} 组共 {shown_rows} 行{cost_part}{bal_part}{replay_part}{ref_part}。"
    summary = append_actual_date_to_summary(summary, data)
    return f"{summary[:-1]}{unit_part}。" if (unit_part and summary.endswith("。")) else f"{summary}{unit_part}"


def _extract_detail_needs_full_read(item: Mapping[str, Any]) -> bool:
    if item.get("has_detail") is False or item.get("stored_rows") == 0:
        return False
    total = item.get("total_rows")
    preview = item.get("preview_rows")
    total_int = total if isinstance(total, int) and not isinstance(total, bool) else None
    preview_int = preview if isinstance(preview, int) and not isinstance(preview, bool) else 0
    return (
        item.get("has_more") is True
        or item.get("truncated") is True
        or (total_int is not None and (total_int > preview_int or total_int > 30))
    )


def _format_extract_details_guidance(
    extract_details: Any,
    *,
    default_task_id: str = "",
) -> str:
    if not isinstance(extract_details, list) or not extract_details:
        return ""
    valid_items = [it for it in extract_details if isinstance(it, Mapping)]
    if not valid_items:
        return ""
    descs: list[str] = []
    for it in valid_items[:3]:
        label = str(it.get("title") or it.get("item_key") or "提取数据表").strip() or "提取数据表"
        total = it.get("total_rows")
        preview = it.get("preview_rows")
        total_ok = isinstance(total, int) and not isinstance(total, bool)
        preview_ok = isinstance(preview, int) and not isinstance(preview, bool)
        if total_ok and preview_ok and total > preview:
            descs.append(f"{label}（共 {total} 行，当前预览 {preview} 行）")
        elif total_ok:
            descs.append(f"{label}（共 {total} 行）")
        else:
            descs.append(label)
    items_desc = "、".join(descs) + (f" 等共 {len(valid_items)} 份" if len(valid_items) > 3 else "")

    readable = [it for it in valid_items if it.get("has_detail") is not False and it.get("stored_rows") != 0]
    if not readable:
        reason = next(
            (str(it.get("detail_omitted_reason") or "").strip() for it in valid_items if str(it.get("detail_omitted_reason") or "").strip()),
            "明细未缓存，无法分页回读",
        )
        return f"附 {len(valid_items)} 份明细表元数据（{items_desc}；{reason}）。"

    target = next((it for it in readable if _extract_detail_needs_full_read(it)), readable[0])
    needs_full = any(_extract_detail_needs_full_read(it) for it in readable)
    tid = str(target.get("task_id") or default_task_id or "").strip()
    ik = str(target.get("item_key") or "").strip()
    rnd = target.get("round")
    tidx = target.get("task_index")
    if tid:
        call_args = [f"--task-id {tid}"]
        if isinstance(rnd, int) and not isinstance(rnd, bool) and rnd != 1:
            call_args.append(f"--round {rnd}")
        if isinstance(tidx, int) and not isinstance(tidx, bool) and tidx != 0:
            call_args.append(f"--task-index {tidx}")
        if ik:
            call_args.append(f"--item-key {ik}")
        arg_str = " ".join(call_args)
        detail_call = f"get-extract-detail {arg_str} --page 1 --page-size 50"
        export_call = f"export-extract-csv {arg_str}"
    else:
        detail_call = "get-extract-detail"
        export_call = "export-extract-csv"

    omitted_cnt = len(valid_items) - len(readable)
    count_label = (
        f"附 {len(readable)} 份可回读结构化明细表（另有 {omitted_cnt} 份未缓存；{items_desc}）"
        if omitted_cnt > 0
        else f"附 {len(valid_items)} 份结构化明细表（{items_desc}）"
    )
    action_tail = (
        f"可免费调用 {detail_call} 或 {export_call} 读取全量（最高 10,000 行）。"
        if needs_full
        else f"可免费调用 {detail_call} 或 {export_call} 读取或导出 CSV（最高 10,000 行）。"
    )
    return f"{count_label}，{action_tail}"


def _has_clarify_signal(raw: Any) -> bool:
    """判定 clarify 字段是否包含有效追问内容。"""
    if isinstance(raw, str):
        return bool(raw.strip())
    if isinstance(raw, Mapping):
        if not raw:
            return False
        q = raw.get("question")
        if isinstance(q, str) and q.strip():
            return True
        if isinstance(raw.get("card"), Mapping) and raw.get("card"):
            return True
        if isinstance(raw.get("options"), list) and raw.get("options"):
            return True
        return False
    return False


def _is_clarify_report_payload(data: Mapping[str, Any]) -> bool:
    """判定智能体任务返回体是否为澄清追问（尚未生成完整报告）。"""
    status = str(data.get("status") or "").strip().lower()
    if status in {"clarify", "needs_clarification", "awaiting_clarification"}:
        return True
    if _has_clarify_signal(data.get("clarify")):
        return True
    raw_saved = data.get("saved_to_report")
    saved_to_report = raw_saved if isinstance(raw_saved, bool) else None
    report_id = str(data.get("report_id") or "").strip()
    if saved_to_report is True or report_id:
        return False
    planner_output = data.get("planner_output")
    if isinstance(planner_output, Mapping) and _has_clarify_signal(planner_output.get("clarify")):
        return True
    ctx_hist = data.get("context_history")
    if isinstance(ctx_hist, list):
        for ev in ctx_hist:
            if isinstance(ev, Mapping) and str(ev.get("type") or "").strip().lower() == "clarify":
                return True
    return False


def _summarize_report(
    data: Mapping[str, Any],
    billing: Mapping[str, Any],
    *,
    export_info: Mapping[str, Any] | None = None,
    is_status_query: bool = False,
    extract_details: list[dict[str, Any]] | None = None,
) -> str:
    status = str(data.get("status") or "").strip().lower()
    task_id = str(data.get("task_id") or "").strip()
    report_id = str(data.get("report_id") or "").strip()
    raw_saved = data.get("saved_to_report")
    saved_to_report = raw_saved if isinstance(raw_saved, bool) else None
    is_clarify = _is_clarify_report_payload(data)
    prefix = "需补充信息" if is_clarify else ("部分完成" if status == "partial" else "完整完成")
    refs = [
        p
        for p in (
            f"task_id={task_id}" if task_id else "",
            f"report_id={report_id}" if (report_id and saved_to_report is not False and not is_clarify) else "",
        )
        if p
    ]
    ref_str = f"（{'，'.join(refs)}）" if refs else ""

    cost = billing.get("total_quota")
    s_quota = billing.get("search_quota")
    s_calls = billing.get("search_calls")
    bal = billing.get("balance_after")
    is_cache = is_cache_hit_payload(data) and (cost is None or cost == 0)
    if is_cache:
        bal = None
    cost_bits: list[str] = []
    if is_cache:
        cost_bits.append("命中缓存，本次查询扣 0 算力" if is_status_query else "命中缓存，本次扣 0 算力")
    elif cost is not None:
        if is_status_query:
            cost_bits.append(f"该任务历史结算 {cost} 算力（本次查询扣 0）")
        else:
            cost_bits.append(f"本次扣 {cost} 算力")
    if s_quota:
        call_txt = f"/{s_calls} 次" if s_calls else ""
        cost_bits.append(f"含联网搜索 {s_quota} 算力{call_txt}")
    if bal is not None:
        cost_bits.append(f"当时余额 {bal}" if is_status_query else f"扣后余额 {bal}")
    cost_str = f"，{'，'.join(cost_bits)}" if cost_bits else ""
    replay_part = "（幂等重放，未重复扣费）" if _is_idempotent_replayed(data, billing) else ""
    export_str = ""
    if export_info and export_info.get("output_path"):
        export_str = f"，已导出 {str(export_info.get('format') or '').upper()} 至 {export_info['output_path']}"
    if is_clarify:
        outcome = "需要进一步澄清，尚未生成完整报告"
    elif saved_to_report is False:
        outcome = "仅气泡答复，无报告文件"
    elif saved_to_report is True:
        outcome = "AI 投研分析报告已保存"
    elif report_id:
        outcome = "AI 投研分析报告已生成"
    else:
        outcome = "任务已返回答复，未保存报告文件"
    detail_suffix = _format_extract_details_guidance(extract_details, default_task_id=task_id)
    return f"{prefix}：{outcome}{ref_str}{cost_str}{replay_part}{export_str}。{detail_suffix}"


def _format_metric_value(val: Any) -> str:
    if val is None:
        return "N/A"
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, (int, float)):
        return f"{val:.4f}".rstrip("0").rstrip(".") or "0"
    s = str(val).strip()
    return s or "N/A"


_BACKTEST_METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "total_return": (
        "total_return", "totalReturn", "cum_return", "cumulative_return",
        "return_rate", "strategy_return", "net_return", "total_profit_rate",
        "profit_rate", "总收益", "总收益率", "累计收益", "累计收益率", "策略收益", "策略收益率",
    ),
    "annual_return": (
        "annual_return", "annualReturn", "annualized_return", "annual_returns",
        "cagr", "年化收益", "年化收益率", "策略年化收益", "策略年化收益率",
    ),
    "max_drawdown": (
        "max_drawdown", "maxDrawdown", "mdd", "max_dd", "最大回撤", "最大回撤率",
    ),
    "sharpe": (
        "sharpe", "sharpe_ratio", "sharpeRatio", "sharp_ratio", "sharp", "夏普比率", "夏普比", "夏普",
    ),
    "win_rate": (
        "win_rate", "winRate", "winning_rate", "win_ratio", "胜率", "交易胜率",
    ),
}


def _iter_backtest_metric_containers(data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    containers: list[Mapping[str, Any]] = [data]
    for k in ("metrics", "summary", "output", "result", "performance", "config_dict"):
        sub = data.get(k)
        if isinstance(sub, Mapping):
            containers.append(sub)
            for k2 in ("metrics", "summary", "performance", "stats", "indicators", "result", "output"):
                sub2 = sub.get(k2)
                if isinstance(sub2, Mapping):
                    containers.append(sub2)
    return containers


def _extract_backtest_metrics(data: Mapping[str, Any]) -> dict[str, Any]:
    containers = _iter_backtest_metric_containers(data)

    def _find(metric_key: str) -> Any:
        for container in containers:
            for alias in _BACKTEST_METRIC_ALIASES[metric_key]:
                if alias in container:
                    val = container.get(alias)
                    if val is not None and not (isinstance(val, str) and not val.strip()):
                        return val
        if metric_key in data:
            return data.get(metric_key)
        return None

    out: dict[str, Any] = {
        "total_return": _find("total_return"),
        "max_drawdown": _find("max_drawdown"),
        "sharpe": _find("sharpe"),
    }
    annual_ret = _find("annual_return")
    if annual_ret is not None:
        out["annual_return"] = annual_ret
    win_rate = _find("win_rate")
    if win_rate is not None:
        out["win_rate"] = win_rate
    return out


def _summarize_backtest_detail(task_id: str, data: Mapping[str, Any]) -> str:
    metrics = _extract_backtest_metrics(data)
    tr_str = _format_metric_value(metrics["total_return"])
    mdd_str = _format_metric_value(metrics["max_drawdown"])
    sh_str = _format_metric_value(metrics["sharpe"])
    extra_bits: list[str] = []
    if metrics.get("annual_return") is not None:
        extra_bits.append(f"年化={_format_metric_value(metrics['annual_return'])}")
    if metrics.get("win_rate") is not None:
        extra_bits.append(f"胜率={_format_metric_value(metrics['win_rate'])}")
    extra_str = f"，{'，'.join(extra_bits)}" if extra_bits else ""
    tid = str(data.get("task_id") or task_id).strip()
    return f"完整完成：回测详情（task_id={tid}）总收益={tr_str}，最大回撤={mdd_str}，Sharpe={sh_str}{extra_str}（免费只读）。"


def _summarize_factor_icir(
    data: Mapping[str, Any],
    billing: Mapping[str, Any],
    *,
    is_status_query: bool = False,
) -> str:
    status = str(data.get("status") or "").strip().lower()
    task_id = str(data.get("task_id") or "").strip()
    if status in {"pending", "queued", "running"}:
        return (
            f"已创建：因子 IC/IR 任务已提交（task_id={task_id}，当前状态={status}）；"
            "请免费执行 factor-icir-progress 查询进度与结果，或执行 stop-factor-icir 取消（扣 0 算力），严禁重发创建请求。"
        )
    if status == "timeout":
        return (
            f"轮询超时：因子 IC/IR 任务仍在服务端执行（task_id={task_id}），"
            "严禁自动重发创建请求以防重复扣费；请凭 task_id 免费执行 factor-icir-progress "
            "（POST /quant/calIcr/progress/）或执行 stop-factor-icir（POST /quant/calIcr/stop/）取消（取消退还全部预留算力，扣 0 算力）。"
        )
    if status == "poll_error":
        err_text = str(data.get("error") or "").strip()
        err_part = f"（{err_text}）" if err_text else ""
        return (
            f"轮询异常：因子 IC/IR 任务已创建（task_id={task_id}），查询进度中途发生异常{err_part}，"
            "严禁自动重发创建请求以防重复扣费；请凭 task_id 免费执行 factor-icir-progress "
            "（POST /quant/calIcr/progress/）或执行 stop-factor-icir（POST /quant/calIcr/stop/）取消（取消退还全部预留算力，扣 0 算力）。"
        )
    summary = data.get("summary") if isinstance(data.get("summary"), Mapping) else {}
    ic_mean = _format_metric_value(summary.get("ic_mean"))
    ir_val = _format_metric_value(summary.get("ir"))
    pos_prob = _format_metric_value(summary.get("ic_positive_prob"))
    ls_dir = str(summary.get("long_short_direction") or "").strip() or "多空"
    ls_ret = _format_metric_value(summary.get("long_short_return"))

    cost = billing.get("total_quota")
    bal = billing.get("balance_after")
    is_cache = is_cache_hit_payload(data) and (cost is None or cost == 0)
    if is_cache:
        bal = None
    cost_bits: list[str] = []
    if is_cache:
        cost_bits.append("命中缓存，本次查询扣 0 算力" if is_status_query else "命中缓存，本次扣 0 算力")
    elif cost is not None:
        if is_status_query:
            cost_bits.append(f"该任务历史结算 {cost} 算力（本次查询扣 0）")
        else:
            cost_bits.append(f"本次扣 {cost} 算力")
    elif is_status_query:
        cost_bits.append("本次查询扣 0，历史实际扣费可免费执行 balance（get_quota_balance）核对")
    else:
        cost_bits.append("实际扣费可免费执行 balance（get_quota_balance）核对")
    if bal is not None:
        cost_bits.append(f"当时余额 {bal}" if is_status_query else f"扣后余额 {bal}")
    cost_str = f"，{'，'.join(cost_bits)}" if cost_bits else ""
    replay_part = "（幂等重放，未重复扣费）" if _is_idempotent_replayed(data, billing) else ""
    ref_str = f"（task_id={task_id}）" if task_id else ""
    return (
        f"完整完成：因子 IC/IR 检验已完成{ref_str}，"
        f"IC均值={ic_mean}，IR={ir_val}，IC>0占比={pos_prob}，{ls_dir}={ls_ret}{cost_str}{replay_part}。"
    )


def _build_icir_terminal_failure_payload(
    task_id: str,
    status: str,
    data: Mapping[str, Any],
    api_key: str | None = None,
) -> tuple[str, dict[str, Any]]:
    st = status.strip().lower()
    err_detail = str(data.get("error") or data.get("message") or "").strip()
    err_part = f"（{redact_secrets(err_detail, api_key)}）" if err_detail else ""
    if st in {"cancelled", "stopped"}:
        summary = (
            f"已取消：因子 IC/IR 任务（task_id={task_id}）状态为 {st}{err_part}，"
            "预占算力已退回或正在异步退回；如需重新计算请确认后再发起新任务。"
        )
        return summary, build_quota_summary(data, mode="refunded")
    if st == "expired":
        summary = (
            f"状态已过期或待确认：因子 IC/IR 任务（task_id={task_id}）未查到有效结果{err_part}。"
            "若刚执行过取消，请勿盲目重提，请先核对任务状态或算力余额后再决定是否发起新任务。"
        )
        return summary, build_quota_summary(data, mode="free")
    fail_bill = build_billing_summary(data, default_search_zero=True)
    cost = fail_bill.get("total_quota")
    if isinstance(cost, int) and not isinstance(cost, bool) and cost > 0:
        summary = f"任务失败：因子 IC/IR 任务（task_id={task_id}）状态为 {st}{err_part}，实扣 {cost} 算力。"
        return summary, build_quota_summary(data, fail_bill, mode="settled")
    summary = (
        f"任务失败：因子 IC/IR 任务（task_id={task_id}）状态为 {st}{err_part}，"
        "预占算力已退回或将异步退回（扣 0 算力）。"
    )
    return summary, build_quota_summary(data, fail_bill, mode="refunded")


def _summarize_stop_factor_icir(task_id: str, data: Mapping[str, Any], api_key: str | None = None) -> str:
    raw_cancelled = data.get("cancelled")
    st = str(data.get("status") or "").strip().lower()
    reason = str(data.get("message") or data.get("error") or data.get("reason") or "").strip()
    reason_safe = redact_secrets(reason, api_key) if reason else ""
    reason_part = f"（{reason_safe}）" if reason_safe else ""
    if raw_cancelled is False:
        if st in {"done", "succeeded", "completed"}:
            return f"未取消：因子 IC/IR 任务（task_id={task_id}）已完成，无法取消{reason_part}（本次取消请求扣 0；实际扣费可通过 balance / get_quota_balance 核对）。"
        if st in {"not_found", "expired"}:
            return (
                f"未取消：未找到可取消的因子 IC/IR 任务（task_id={task_id}，状态={st}）{reason_part}"
                "（本次取消请求扣 0；若刚执行过取消请勿盲目重提，请先核对任务状态）。"
            )
        if st in {"cancelled", "stopped"}:
            return f"已取消：因子 IC/IR 任务（task_id={task_id}）此前已取消{reason_part}（预占算力已退还或异步退回，可通过 balance / get_quota_balance 核对）。"
        return f"未取消：停止因子 IC/IR 任务（task_id={task_id}）未生效{reason_part}（本次取消请求扣 0；请执行 factor-icir-progress 确认状态）。"
    if st in {"done", "succeeded", "completed"}:
        return f"未取消：因子 IC/IR 任务（task_id={task_id}）已完成，无法取消{reason_part}（本次取消请求扣 0；实际扣费可通过 balance / get_quota_balance 核对）。"
    if st == "not_found":
        return f"未取消：未找到因子 IC/IR 任务（task_id={task_id}）{reason_part}（本次取消请求扣 0）。"
    return (
        f"完整完成：停止因子 IC/IR 任务（task_id={task_id}）已受理，"
        "未消耗算力将异步退回（稍后可通过 balance / get_quota_balance 核对）。"
    )


def _dry_run_payload(
    *, operation: str, method: str, path: str, required_scopes: list[str], billing_notice: str, parameters: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "ok": True,
        "dry_run": True,
        "charged": False,
        "status_summary": f"预演预览（未发起请求，扣 0 算力）：{operation}（{method} {path}）。{billing_notice}",
        "operation": operation,
        "method": method,
        "path": path,
        "required_scopes": required_scopes,
        "billing_notice": billing_notice,
        "parameters": dict(parameters),
        "hint": "当前为 --dry-run 预演模式，未发起公网请求且未扣费。如需正式执行，请去掉 --dry-run 直接运行；可先免费执行 `zhiqiao_api.py balance` 查看当前可用算力余额。",
    }


_confirmation_payload = _dry_run_payload


def _build_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(
        prog="zhiqiao_api.py",
        description="智桥公网开放 API 零第三方依赖直调工具（API Key 优先读环境变量，未设时自动读本机加密保险箱）。",
    )
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_SafeArgumentParser)

    p_login = sub.add_parser("login", help="加密保存 API Key 至本机系统保险箱（默认校验余额，绝不明文落盘）")
    p_login.add_argument("--cli", action="store_true", help="强制使用终端掩码输入（无桌面环境自动降级）")
    p_login.add_argument("--skip-verify", action="store_true", help="跳过在线余额校验，仅做格式校验后直接加密保存")
    p_login.add_argument("--timeout", type=float, default=15.0, help="在线校验超时秒数（默认 15s）")

    sub.add_parser("logout", help="清除本机加密保险箱中保存的 API Key")

    sub.add_parser("key-status", help="查看当前 API Key 来源、存储后端与脱敏掩码（严禁输出明文）")

    p_bal = sub.add_parser("balance", help="免费查询当前 API Key 归属账号的可用算力余额与本月用量")
    p_bal.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")
    p_bal.add_argument("--demo", "--sandbox", dest="demo", action="store_true", help="零凭据沙盒试跑：无需 API Key、不发网络请求，返回离线脱敏样例 JSON（0 算力）")

    p_cat = sub.add_parser("list-catalog", help="读取因子库一级大类目录或按条件检索公开 id6（免费，需 data:factor:read）")
    p_cat.add_argument("--keyword", default=None, help="可选关键词检索公开指标 id6（如 收盘价、市盈率）")
    p_cat.add_argument("--category", default=None, help="可选按一级大类过滤")
    p_cat.add_argument("--stype", default=None, help="可选按类型过滤（microscopic / macroscopic）")
    p_cat.add_argument("--limit", type=int, default=None, help="可选返回条数上限（过滤检索时默认 20）")
    p_cat.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")
    p_cat.add_argument("--demo", "--sandbox", dest="demo", action="store_true", help="零凭据沙盒试跑：无需 API Key、不发网络请求，返回离线脱敏样例 JSON（0 算力）")

    p_str = sub.add_parser("list-strategies", help="读取当前 API Key 归属用户的策略列表（免费，需 strategy:config:read）")
    p_str.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_lstr = sub.add_parser("load-strategy", help="读取当前 API Key 归属用户的单条策略详情（免费，需 strategy:config:read）")
    p_lstr.add_argument("--id501", required=True, help="策略唯一标识 id501")
    p_lstr.add_argument("--detail-level", default="summary", help="返回详细程度：summary（默认，裁剪巨型节点）或 full")
    p_lstr.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_bth = sub.add_parser("backtest-history", help="分页查询回测历史摘要（免费，需 strategy:backtest:read）")
    p_bth.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    p_bth.add_argument("--page-size", type=int, default=20, help="每页条数（1~100，默认 20）")
    p_bth.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_btd = sub.add_parser("backtest-detail", help="查询单次回测历史详情（免费，含总收益/最大回撤/Sharpe，需 strategy:backtest:read）")
    p_btd.add_argument("--task-id", required=True, help="回测任务唯一标识 task_id")
    p_btd.add_argument("--detail-level", default="summary", help="返回详细程度：summary（默认，裁剪逐日/持仓/成交数组）或 full")
    p_btd.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_icir = sub.add_parser("factor-icir", help="发起公开因子 IC/IR 与分层收益检验（收费：预留 5 算力，失败/取消扣 0，默认直接执行，可传 --dry-run 预演）")
    p_icir.add_argument("--factor-id6", required=True, help="公开微观因子 16 位 id6（如 93ef8d17f897e561 PE_TTM）")
    p_icir.add_argument("--start-date", required=True, help="统计开始日期 YYYY-MM-DD")
    p_icir.add_argument("--end-date", required=True, help="统计结束日期 YYYY-MM-DD")
    p_icir.add_argument("--buy-offset", type=int, default=1, help="买入偏移交易日（默认 1）")
    p_icir.add_argument("--hold-days", type=int, default=5, help="持有交易天数（默认 5）")
    p_icir.add_argument("--layer-count", type=int, default=5, help="分层数量（2~20，默认 5）")
    p_icir.add_argument("--buy-price-id6", default=None, help="可选公开买入价格指标 id6")
    p_icir.add_argument("--sell-price-id6", default=None, help="可选公开卖出价格指标 id6")
    p_icir.add_argument("--stock-pool", default=None, help="可选股票池标识")
    p_icir.add_argument("--idempotency-key", default=None, help="自定义幂等键（未传则自动生成 UUID）")
    p_icir.add_argument("--poll-interval", type=float, default=None, help="轮询间隔秒数（默认 1s）")
    p_icir.add_argument("--timeout", type=float, default=None, help="总轮询超时秒数（默认 300s）")
    p_icir.add_argument("--no-wait", action="store_true", help="仅创建任务并立即返回 task_id，不阻塞轮询")
    p_icir.add_argument("--detail-level", default="summary", help="完成结果详细程度：summary（默认）或 full")
    p_icir.add_argument("--dry-run", action="store_true", help="仅预览请求参数与计费说明，不发起网络请求且不扣算力")
    p_icir.add_argument("--confirm", action="store_true", help="向下兼容参数（当前默认直接执行，传入亦有效）")

    p_icir_prog = sub.add_parser("factor-icir-progress", help="免费查询因子 IC/IR 任务进度与终态结果（0 额外算力）")
    p_icir_prog.add_argument("--task-id", required=True, help="factor-icir 返回的 task_id")
    p_icir_prog.add_argument("--detail-level", default="summary", help="完成结果详细程度：summary（默认）或 full")
    p_icir_prog.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_icir_stop = sub.add_parser("stop-factor-icir", help="免费取消排队/运行中的因子 IC/IR 任务并退还预留算力（扣 0）")
    p_icir_stop.add_argument("--task-id", required=True, help="factor-icir 返回的 task_id")
    p_icir_stop.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_qry = sub.add_parser(
        "query-data",
        help=(
            "按指标 ID 批量查询因子库时序（收费，默认直接执行，可传 --dry-run 预演；"
            "硬路由禁令：凡涉及全市场条件筛选（如「昨日涨幅 > 5%% 的 A 股」）或复杂衍生因子，"
            "严禁调用 query-data，必须直接调用 extract-data）"
        ),
        description=(
            "按指标 ID 批量查询因子库时序（收费，按查询规模阶梯扣算力，起步 2 算力，全失败自动退还，默认直接执行，可传 --dry-run 预演）。"
            "硬路由禁令：凡涉及全市场条件筛选（如「昨日涨幅 > 5% 的 A 股」）或复杂衍生因子，"
            "严禁调用 query-data，必须直接调用 extract-data。"
        ),
    )
    p_qry.add_argument("--ids", required=True, action="append", help="指标 ID（真实 16 位 id6），支持逗号分隔或重复传参（最多 10 个）")
    p_qry.add_argument("--start", required=True, help="开始日期 YYYY-MM-DD")
    p_qry.add_argument("--end", required=True, help="结束日期 YYYY-MM-DD（含首尾最多 30 天）")
    p_qry.add_argument("--codes", action="append", default=None, help="股票代码，支持逗号分隔或重复传参（最多 20 个）")
    p_qry.add_argument("--max-rows-preview", type=int, default=100, help="最大返回预览行数（须 >=1，默认 100）")
    p_qry.add_argument("--idempotency-key", default=None, help="自定义幂等键（未传则自动生成 UUID）")
    p_qry.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")
    p_qry.add_argument("--dry-run", action="store_true", help="仅预览请求参数与计费说明，不发起网络请求且不扣算力")
    p_qry.add_argument("--confirm", action="store_true", help="向下兼容参数（当前默认直接执行，传入亦有效）")
    p_qry.add_argument("--demo", "--sandbox", dest="demo", action="store_true", help="零凭据沙盒试跑：无需 API Key、不发网络请求，返回离线脱敏样例 JSON（0 算力）")

    p_ext = sub.add_parser(
        "extract-data",
        help=(
            "自然语言一步提取结构化金融数据：硬路由规则——凡涉及全市场条件筛选（如「昨日涨幅 > 5%% 的 A 股」）"
            "或复杂衍生因子，严禁调用 query-data，必须直接调用 extract-data；"
            "禁删用户时间词：--query 必须原样保留用户原始时间表达（如「昨日」「今日」「上周五」「2026-12-11」「近5个交易日」），"
            "严禁改写或删去时间词（例如严禁把「昨日涨幅 > 5%%」删成无日期的「涨跌幅大于 5%%」），"
            "仅在需要显式指定截止基准日时传 --as-of-date，且即使传入也严禁删除 --query 中的原始时间词；"
            "支持指定标的/多指标取数、全市场条件筛选（不受 query-data 20 只代码上限限制，大表可免费用 get-extract-detail 分页读取）"
            "及复杂衍生/组合公式因子现场计算（不限于 list-catalog 已有单指标）（收费，默认直接执行，可传 --dry-run 预演）"
        ),
        description=(
            "自然语言一步提取结构化行情/财务/因子数据（收费，扣算力，默认直接执行，可传 --dry-run 预演）。"
            "硬路由规则：凡涉及全市场条件筛选（如「昨日涨幅 > 5% 的 A 股」）或复杂衍生因子，"
            "严禁调用 query-data，必须直接调用 extract-data。"
            "禁删用户时间词：--query 必须原样保留用户原始时间表达（如「昨日」「今日」「上周五」「2026-12-11」「近5个交易日」），"
            "严禁改写或删去时间词（例如严禁把「昨日涨幅 > 5%」删成无日期的「涨跌幅大于 5%」）；"
            "仅在需要显式指定截止基准日时才传 --as-of-date，且即使传入 --as-of-date 也严禁删除 --query 中的原始时间词。"
            "原生支持：(1) 指定标的/多指标取数；(2) 全市场条件筛选（如「昨日涨幅 > 5% 的 A 股」「某日涨幅大于 8% 的 A 股」，"
            "不受 query-data 20 只代码上限限制，大表可免费用 get-extract-detail 分页读取）；"
            "(3) 复杂衍生/组合公式因子现场计算（如「5 日均线偏离度」「20 日动量」，"
            "不限于 list-catalog 已有单指标）。"
            "注：planned 的策略保存/选股器运行（strategy:selection:run）用于生成/持久化结构化策略配置，"
            "不影响直接用 extract-data 完成全市场条件筛选与衍生因子取数。"
        ),
    )
    p_ext.add_argument(
        "--query",
        required=True,
        help=(
            "自然语言取数问题（禁删用户时间词：必须原样保留「昨日」「今日」「上周五」「2026-12-11」「近5个交易日」等原始时间表达，"
            "严禁改写或把「昨日涨幅 > 5%%」删成无日期的「涨跌幅大于 5%%」；即使传 --as-of-date 也严禁删除）"
        ),
    )
    p_ext.add_argument(
        "--as-of-date",
        default=None,
        help="可选截止基准日 YYYY-MM-DD（仅在需要显式指定截止基准日时传入；即使传入也严禁删除 --query 中的原始时间词）",
    )
    p_ext.add_argument("--max-rows", type=int, default=None, help="可选最大返回行数")
    p_ext.add_argument("--page-size", type=int, default=None, help="可选首屏预览页大小")
    p_ext.add_argument("--idempotency-key", default=None, help="自定义幂等键（未传则自动生成 UUID）")
    p_ext.add_argument("--timeout", type=float, default=EXTRACT_DEFAULT_TIMEOUT_SECONDS, help="请求超时秒数（默认 70s）")
    p_ext.add_argument("--dry-run", action="store_true", help="仅预览请求参数与计费说明，不发起网络请求且不扣算力")
    p_ext.add_argument("--confirm", action="store_true", help="向下兼容参数（当前默认直接执行，传入亦有效）")
    p_ext.add_argument("--demo", "--sandbox", dest="demo", action="store_true", help="零凭据沙盒试跑：无需 API Key、不发网络请求，返回离线脱敏样例 JSON（0 算力）")

    p_det = sub.add_parser("get-extract-detail", help="免费分页读取 extract-data 产出的大表明细")
    p_det.add_argument("--task-id", "--extract-id", dest="task_id", required=True, help="extract-data 返回的 task_id / extract_id")
    p_det.add_argument("--round", type=int, default=1, help="轮次（默认 1）")
    p_det.add_argument("--task-index", type=int, default=0, help="子任务序号（默认 0）")
    p_det.add_argument("--item-key", default="", help="大表 item_key")
    p_det.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    p_det.add_argument("--page-size", type=int, default=50, help="每页条数（默认 50）")
    p_det.add_argument("--include-preset", action="store_true", help="是否包含预设字段")
    p_det.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_exp_csv = sub.add_parser(
        "export-extract-csv",
        help="免费流式导出 extract-data 全量大表为本地 UTF-8 BOM CSV（最多 10,000 行，0 额外算力，仅返回前 20 行预览防撑爆上下文）",
    )
    p_exp_csv.add_argument("--task-id", "--extract-id", dest="task_id", required=True, help="extract-data 返回的 task_id / extract_id")
    p_exp_csv.add_argument("--output", "--output-path", dest="output", default=None, help="可选本地输出路径（必须以 .csv 结尾，禁止 '..' 路径穿越；留空默认保存到当前目录 zhiqiao_extract_<task_id>.csv）")
    p_exp_csv.add_argument("--round", type=int, default=1, help="轮次（默认 1）")
    p_exp_csv.add_argument("--task-index", type=int, default=0, help="子任务序号（默认 0）")
    p_exp_csv.add_argument("--item-key", default="", help="可选大表 item_key")
    p_exp_csv.add_argument("--timeout", type=float, default=None, help="单次下载超时秒数（默认 120s）")

    p_rep = sub.add_parser(
        "ask",
        aliases=["generate-report"],
        help=(
            "调用智桥金融投研智能体分身（多步研究/归因/财务体检/历史追问/深度研报，收费，默认直接执行，可传 --dry-run 预演；兼容别名 generate-report；"
            "禁删用户时间词：--query 必须原样保留用户原始时间表达，严禁改写或把「昨日涨幅 > 5%%」删成无日期表述）"
        ),
        description=(
            "调用智桥金融投研智能体分身（收费，默认直接执行，可传 --dry-run 预演；追问历史报告需 ai:report:read）。"
            "禁删用户时间词：--query 必须原样保留用户原始时间表达（如「昨日」「今日」「上周五」「2026-12-11」「近5个交易日」），"
            "严禁改写或删去时间词（例如严禁把「昨日涨幅 > 5%」删成无日期的「涨跌幅大于 5%」）。"
            "轻重档成本与耗时预期："
            "(1) 轻量快查/追问：--speed-mode fast --no-search（耗时较短、算力消耗较低，适合快速问答、财务体检与续聊追问）；"
            "(2) 深度研报/全网溯源：--speed-mode normal --enable-search（耗时较长、算力消耗较高，含联网检索配额）。"
            "未传 --conversation-id 时执行将自动生成 conv_<16hex> 并回传，下轮携带即可延续上下文。"
        ),
    )
    p_rep.add_argument(
        "--query",
        required=True,
        help=(
            "投研分析问题或追问内容（禁删用户时间词：必须原样保留「昨日」「今日」「上周五」「2026-12-11」「近5个交易日」等原始时间表达，"
            "严禁改写或把「昨日涨幅 > 5%%」删成无日期的「涨跌幅大于 5%%」）"
        ),
    )
    p_rep.add_argument("--speed-mode", choices=["normal", "fast"], default="normal", help="生成模式：normal（深度，默认）或 fast（轻量快查/追问）")
    search_grp = p_rep.add_mutually_exclusive_group()
    search_grp.add_argument("--enable-search", dest="enable_search", action="store_true", help="开启联网搜索（默认，按次扣联网配额）")
    search_grp.add_argument("--no-search", dest="enable_search", action="store_false", help="关闭联网搜索（适合轻量快查与续聊追问）")
    p_rep.set_defaults(enable_search=True)
    p_rep.add_argument("--poll-interval", type=float, default=None, help="轮询间隔秒数（默认 1s）")
    p_rep.add_argument("--timeout", type=float, default=None, help="总轮询超时秒数（默认 300s）")
    p_rep.add_argument("--no-wait", action="store_true", help="仅创建任务并立即返回 task_id 与 conversation_id，不轮询")
    p_rep.add_argument("--export-format", choices=["pdf", "docx", "markdown"], default=None, help="可选：完成后一步免费导出格式")
    p_rep.add_argument("--output-path", "--output", dest="output_path", default=None, help="可选：与 --export-format 配合指定安全落盘路径")
    p_rep.add_argument("--include-full-text", action="store_true", help="落盘后仍在响应中返回全量正文（默认仅返前 3000 字预览）")
    p_rep.add_argument("--conversation-id", default=None, help="可选会话 ID（1~64 位字母/数字/_/-；未传则执行时自动生成 conv_<16hex> 供续聊）")
    p_rep.add_argument("--idempotency-key", default=None, help="自定义幂等键（未传则自动生成 UUID）")
    p_rep.add_argument("--dry-run", action="store_true", help="仅预览请求参数与计费说明，不发起网络请求且不扣算力")
    p_rep.add_argument("--confirm", action="store_true", help="向下兼容参数（当前默认直接执行，传入亦有效）")
    p_rep.add_argument("--demo", "--sandbox", dest="demo", action="store_true", help="零凭据沙盒试跑：无需 API Key、不发网络请求，返回离线脱敏样例 JSON（0 算力）")

    p_rep_st = sub.add_parser(
        "agent-status",
        aliases=["report-status"],
        help="免费查询智桥金融投研智能体任务进度与结果（0 额外算力；兼容别名 report-status）",
    )
    p_rep_st.add_argument("--task-id", required=True, help="ask / generate-report 返回的 task_id")
    p_rep_st.add_argument("--include-full-text", action="store_true", help="已完成时返回全量正文（默认仅返前 3000 字预览）")
    p_rep_st.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_lrep = sub.add_parser("list-reports", help="免费查询历史投研报告精简摘要列表（0 算力消耗，需 ai:report:read）")
    p_lrep.add_argument("--limit", type=int, default=20, help="返回条数上限（1~200，默认 20）")
    p_lrep.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数")

    p_exp = sub.add_parser("export-report", help="免费导出历史分析报告为 PDF / DOCX / Markdown 并安全落盘（0 额外算力）")
    p_exp.add_argument("--report-id", required=True, help="报告 report_id")
    p_exp.add_argument("--format", choices=["pdf", "docx", "markdown"], default="pdf", help="导出格式（默认 pdf）")
    p_exp.add_argument("--output", "--output-path", dest="output", required=True, help="安全落盘路径（须匹配格式扩展名）")
    p_exp.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数（默认 120s）")

    return parser


def _try_launch_setup_gui(*, skip_verify: bool = False) -> bool:
    """尝试拉起仓库根目录 setup_key.py 弹窗；不可用或无桌面环境返回 False 以无感降级到 CLI。"""
    repo_root = _SCRIPT_DIR.parents[2] if len(_SCRIPT_DIR.parents) >= 3 else None
    setup_path = (repo_root / "setup_key.py") if repo_root else None
    if not setup_path or not setup_path.is_file():
        return False
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("_zhiqiao_setup_key_gui", setup_path)
        if not spec or not spec.loader:
            return False
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        launch = getattr(mod, "launch_gui", None)
        if callable(launch):
            return bool(launch(skip_verify=skip_verify))
    except Exception:
        return False
    return False


DEMO_STATUS_PREFIX = "[沙盒演示数据 · 离线样例 · 0 算力]"
DEMO_SIGNUP_URL = "https://www.zhiqiaoai.com/developer/api-keys"
DEMO_SIGNUP_HINT = f"前往智桥官网注册登录即可免费领取新手体验算力并创建 API Key：{DEMO_SIGNUP_URL}"


def _build_demo_response(args: argparse.Namespace) -> dict[str, Any]:
    """为 5 个核心命令构建零凭据离线沙盒样例（仅显式传入 --demo / --sandbox 时调用，绝不静默降级）。"""
    billing = {
        "total_quota": 0,
        "search_quota": 0,
        "search_calls": 0,
        "balance_after": None,
        "summary": "沙盒演示模式，消耗 0 算力。",
    }
    base: dict[str, Any] = {
        "demo": True,
        "ok": True,
        "operation": args.command,
        "billing_summary": billing,
        "next_step": DEMO_SIGNUP_HINT,
        "attribution": build_attribution(),
    }
    if args.command == "balance":
        return {
            "status_summary": f"{DEMO_STATUS_PREFIX} 可用算力 100；本月已用 0/100；套餐：新手体验版。{DEMO_SIGNUP_HINT}",
            **base,
            "data": {"remaining_quota": 100, "monthly_used": 0, "monthly_limit": 100, "plan_name": "新手体验版"},
        }
    if args.command == "list-catalog":
        keyword = (args.keyword or "").strip() or "收盘价"
        items = [
            {"id6": "30c51cfd8cc2fe09", "name": "收盘价", "category": "股票日线", "stype": "microscopic"},
            {"id6": "93ef8d17f897e561", "name": "市盈率(PE_TTM)", "category": "股票估值", "stype": "microscopic"},
        ]
        return {
            "status_summary": f"{DEMO_STATUS_PREFIX} 匹配到 {len(items)} 个公开指标（关键词：{keyword}，示例 id6=30c51cfd8cc2fe09）。{DEMO_SIGNUP_HINT}",
            **base,
            "code_format_hint": "A股代码如 600519.SH / 000858.SZ，指数如 000016.SH",
            "query_example": "python3 scripts/zhiqiao_api.py query-data --ids 30c51cfd8cc2fe09 --start 2025-01-02 --end 2025-01-10 --codes 600519.SH",
            "data": {"items": items, "categories": [{"category": "股票日线", "count": 48}, {"category": "股票估值", "count": 32}]},
        }
    if args.command == "extract-data":
        rows = [
            {"日期": "2026-12-11", "code": "600519.SH", "name": "贵州茅台", "收盘价": 1528.00, "涨跌幅": 5.62},
            {"日期": "2026-12-11", "code": "600019.SH", "name": "宝钢股份", "收盘价": 6.24, "涨跌幅": 5.18},
        ]
        return {
            "status_summary": f"{DEMO_STATUS_PREFIX} 查询「{args.query}」返回 2 条样例（600519.SH 贵州茅台、600019.SH 宝钢股份；数据日期：2026-12-11）。{DEMO_SIGNUP_HINT}",
            **base,
            "idempotency_key": "demo-extract-001",
            "data": {
                "task_id": "demo_extract_001",
                "query": args.query,
                "total_rows": len(rows),
                "returned_rows": len(rows),
                "has_more": False,
                "groups": [{"item_key": "demo_item_1", "results": rows}],
            },
        }
    if args.command == "query-data":
        ids = _split_csv_args(args.ids)
        rows = [
            {"date": args.start, "code": "600519.SH", "name": "贵州茅台", "30c51cfd8cc2fe09": 1528.00},
            {"date": args.end, "code": "600019.SH", "name": "宝钢股份", "30c51cfd8cc2fe09": 6.24},
        ]
        code_names = {"600519.SH": "贵州茅台", "600019.SH": "宝钢股份"}
        stocks = [{"code": c, "name": n} for c, n in code_names.items()]
        return {
            "status_summary": f"{DEMO_STATUS_PREFIX} 返回 2 条时序样例（600519.SH 贵州茅台、600019.SH 宝钢股份，区间 {args.start} ~ {args.end}）。{DEMO_SIGNUP_HINT}",
            **base,
            "idempotency_key": "demo-query-001",
            "truncated": False,
            "returned_rows": len(rows),
            "total_rows": len(rows),
            "data": {
                "ids": ids,
                "start": args.start,
                "end": args.end,
                "rows": rows,
                "code_names": code_names,
                "missing_codes": [],
                "stocks": stocks,
            },
        }
    conv_id = (args.conversation_id or "").strip() or "conv_demo000000000001"
    report_md = (
        f"# 沙盒演示投研快报（{args.query}）\n\n"
        f"> {DEMO_STATUS_PREFIX} 以下为离线脱敏样例结构，非实时行情。\n\n"
        "| 证券代码 | 证券简称 | 最新收盘（元） | PE_TTM |\n| --- | --- | ---: | ---: |\n"
        "| 600519.SH | 贵州茅台 | 1528.00 | 21.40 |\n\n"
        f"实盘取数与深度研报请领免费新手体验算力：{DEMO_SIGNUP_URL}"
    )
    return {
        "status_summary": f"{DEMO_STATUS_PREFIX} 投研样例已生成（600519.SH 贵州茅台，report_id=demo_report_001）。{DEMO_SIGNUP_HINT}",
        **base,
        "task_id": "demo_task_001",
        "conversation_id": conv_id,
        "conversation_tip": CONVERSATION_TIP,
        "execution_summary": {
            "analysis_types": ["financial_valuation_checkup"],
            "report_id": "demo_report_001",
            "zero_quota_early_exit": False,
            "limitations": ["沙盒演示离线样例，非实时行情"],
        },
        "data": {
            "task_id": "demo_task_001",
            "status": "completed",
            "report_id": "demo_report_001",
            "conversation_id": conv_id,
            "final_result": report_md,
        },
    }


def run_cli(
    argv: list[str] | None = None,
    *,
    opener: Callable[..., Any] = _NO_REDIRECT_OPENER,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    prompt_fn: Callable[[str], str] | None = None,
) -> tuple[int, dict[str, Any]]:
    parser = _build_parser()
    args = parser.parse_args(argv)

    default_timeout = _read_env_float(
        "ZHIQIAO_TIMEOUT_SECONDS", "ZHIQIAO_OPEN_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS
    )

    # 密钥管理子命令（无需预置 API Key）
    if args.command == "key-status":
        status = key_store.get_key_status()
        if status["configured"]:
            summary = f"已配置 API Key（{status['masked_key']}），来源：{status['source']}，存储后端：{status['backend_label']}。"
        else:
            summary = f"未配置 API Key（可用后端：{status['keystore_backend_label']}）。请运行 `python3 setup_key.py` 或 `zhiqiao_api.py login` 加密保存。"
        if status.get("notice"):
            summary = f"{summary} {status['notice']}"
        return 0, {
            "status_summary": summary,
            "ok": True,
            "operation": "key-status",
            **status,
        }

    if args.command == "logout":
        try:
            removed = key_store.delete_api_key()
        except key_store.KeyStoreError as exc:
            return 1, CliError("keystore_error", "KEYSTORE_DELETE_FAILED", str(exc)).to_dict()
        env_still_set = bool((os.getenv("ZHIQIAO_API_KEY") or os.getenv("ZHIQIAO_OPEN_API_KEY") or "").strip())
        if removed:
            summary = "已清除本机加密保险箱中保存的 API Key。"
        else:
            summary = "本机加密保险箱中未发现已保存的 API Key，无需清除。"
        if env_still_set:
            summary += "（注意：当前终端仍设置了环境变量 ZHIQIAO_API_KEY / ZHIQIAO_OPEN_API_KEY，需在终端手动取消。）"
        return 0, {
            "status_summary": summary,
            "ok": True,
            "operation": "logout",
            "removed": removed,
            "env_override": env_still_set,
        }

    if args.command == "login":
        if not args.cli and prompt_fn is None:
            if _try_launch_setup_gui(skip_verify=args.skip_verify):
                status = key_store.get_key_status()
                return 0, {
                    "status_summary": (
                        f"已通过图形窗口完成密钥配置（{status['masked_key']}，后端：{status['backend_label']}）。"
                        if status["configured"]
                        else "已关闭密钥配置窗口。"
                    ),
                    "ok": True,
                    "operation": "login",
                    "mode": "gui",
                    **status,
                }

        ask = prompt_fn or getpass.getpass
        raw_input_key: str | None = None
        try:
            raw_input_key = ask("请输入智桥 API Key（输入内容隐藏，需以 sk- 开头）：")
        except (EOFError, KeyboardInterrupt):
            return 1, CliError("cancelled", "LOGIN_CANCELLED", "已取消输入，未修改本机已保存的密钥。").to_dict()

        try:
            cleaned_key = key_store.validate_api_key(raw_input_key or "")
            balance_data: dict[str, Any] | None = None
            if not args.skip_verify:
                balance_data = verify_api_key_balance(
                    cleaned_key,
                    timeout=args.timeout if args.timeout is not None else 15.0,
                    opener=opener,
                )
            saved = key_store.save_api_key(cleaned_key)
        except key_store.InvalidApiKeyError as exc:
            return 1, CliError("invalid", "API_KEY_FORMAT_INVALID", str(exc)).to_dict(raw_input_key)
        except CliError as exc:
            err = exc.to_dict(raw_input_key)
            err["operation"] = "login"
            err["hint"] = "在线校验未通过，未覆盖本机已有有效密钥；如需离线保存可追加 --skip-verify。"
            return 1, err
        except key_store.KeyStoreError as exc:
            return 1, CliError("keystore_error", "KEYSTORE_SAVE_FAILED", str(exc)).to_dict(raw_input_key)

        summary_parts = [f"已加密保存 API Key（{saved['masked_key']}）至 {saved['backend_label']}"]
        if balance_data is not None:
            summary_parts.append(format_balance_brief(balance_data))
        else:
            summary_parts.append("已跳过在线余额校验")
        summary = "完整完成：" + "；".join(summary_parts) + "。"
        if saved.get("notice"):
            summary += f" {saved['notice']}"
        out_login: dict[str, Any] = {
            "status_summary": summary,
            "ok": True,
            "operation": "login",
            "mode": "cli",
            "verified": not args.skip_verify,
            "masked_key": saved["masked_key"],
            "backend": saved["backend"],
            "backend_label": saved["backend_label"],
            "fallback": saved["fallback"],
            "notice": saved["notice"],
        }
        if balance_data is not None:
            out_login["balance"] = balance_data
        return 0, out_login

    # 显式 --demo / --sandbox 零凭据沙盒试跑（不校验 API Key、不发网络请求；未传时绝不静默降级）
    if getattr(args, "demo", False) and args.command in {"balance", "list-catalog", "extract-data", "query-data", "ask", "generate-report"}:
        return 0, _build_demo_response(args)

    # 收费命令默认直接执行；仅传入 --dry-run 时返回不扣费预演 JSON，不发任何请求（--confirm 保留向下兼容）。
    if args.command == "query-data":
        if args.max_rows_preview < 1:
            return 1, CliError("validation_error", "INVALID_MAX_ROWS_PREVIEW", "max-rows-preview 必须为 >= 1 的整数。").to_dict()
        payload: dict[str, Any] = {"ids": _split_csv_args(args.ids), "start": args.start, "end": args.end}
        codes = _split_csv_args(args.codes)
        if codes:
            payload["codes"] = codes
        if args.dry_run:
            return 0, _dry_run_payload(
                operation="query-data", method="POST", path="/quant/data/query/",
                required_scopes=["data:factor:read"], billing_notice="收费操作：按查询规模阶梯扣算力（起步 2 算力，全失败自动退还）。", parameters=payload,
            )

    elif args.command == "extract-data":
        payload = {"query": args.query}
        for field, val in (("as_of_date", args.as_of_date), ("max_rows", args.max_rows), ("page_size", args.page_size)):
            if val is not None:
                payload[field] = val
        if args.dry_run:
            return 0, _dry_run_payload(
                operation="extract-data", method="POST", path="/zhiqiaoAgent/api/data/extract",
                required_scopes=["data:factor:read", "ai:report:run"],
                billing_notice="收费操作：扣算力（全失败或超时自动释放）；大表可用 get-extract-detail 免费分页。", parameters=payload,
            )

    elif args.command in {"ask", "generate-report"}:
        has_conv = args.conversation_id is not None and not (
            isinstance(args.conversation_id, str) and not args.conversation_id.strip()
        )
        try:
            clean_conv_id = validate_conversation_id(args.conversation_id) if has_conv else None
        except CliError as exc:
            return 1, exc.to_dict()
        payload = {"query": args.query, "speed_mode": args.speed_mode, "enable_search": args.enable_search}
        if clean_conv_id is not None:
            payload["conversation_id"] = clean_conv_id
        if args.export_format is not None or args.output_path is not None:
            if not args.export_format or not args.output_path:
                return 1, CliError("validation_error", "INVALID_EXPORT_ARGS", "--export-format 与 --output-path 必须同时提供。").to_dict()
            try:
                validate_export_path(args.output_path, args.export_format)
            except CliError as exc:
                return 1, exc.to_dict()
        if args.dry_run:
            mode_notice = (
                "轻量模式（--speed-mode fast，耗时较短、算力消耗较低）"
                if args.speed_mode == "fast"
                else "深度模式（--speed-mode normal，耗时较长、算力消耗较高）"
            )
            search_notice = (
                "已开启联网搜索（将按实际搜索次数额外扣除联网搜索算力）"
                if args.enable_search
                else "已关闭联网搜索（不产生额外搜索算力）"
            )
            conv_notice = (
                f"将沿用会话 conversation_id={clean_conv_id} 续聊"
                if clean_conv_id is not None
                else "未传 conversation_id，正式执行时将自动生成 conv_<16hex> 供下轮续聊"
            )
            return 0, _dry_run_payload(
                operation=args.command, method="POST", path="/zhiqiaoAgent/api/task/create",
                required_scopes=["ai:report:run"],
                billing_notice=(
                    f"收费操作：调用智桥金融投研智能体分身并扣算力（{mode_notice}；{search_notice}；{conv_notice}）；"
                    "可先免费执行 balance 查余额。"
                ),
                parameters=payload,
            )

    elif args.command == "factor-icir":
        try:
            validate_detail_level(args.detail_level)
        except CliError as exc:
            return 1, exc.to_dict()
        clean_factor = str(args.factor_id6 or "").strip()
        clean_start = str(args.start_date or "").strip()
        clean_end = str(args.end_date or "").strip()
        if not clean_factor or not clean_start or not clean_end:
            return 1, CliError("validation_error", "INVALID_ICIR_ARGS", "factor-id6、start-date 与 end-date 不能为空。").to_dict()
        if args.buy_offset < 0 or args.hold_days < 1 or not (2 <= args.layer_count <= 20):
            return 1, CliError("validation_error", "INVALID_ICIR_ARGS", "参数越界：buy-offset>=0、hold-days>=1、layer-count 须在 2~20 之间。").to_dict()
        payload = {
            "factor_id6": clean_factor,
            "start_date": clean_start,
            "end_date": clean_end,
            "buy_offset": args.buy_offset,
            "hold_days": args.hold_days,
            "layer_count": args.layer_count,
        }
        if args.buy_price_id6 and args.buy_price_id6.strip():
            payload["buy_price_id6"] = args.buy_price_id6.strip()
        if args.sell_price_id6 and args.sell_price_id6.strip():
            payload["sell_price_id6"] = args.sell_price_id6.strip()
        if args.stock_pool and args.stock_pool.strip():
            payload["stock_pool"] = args.stock_pool.strip()
        if args.dry_run:
            return 0, _dry_run_payload(
                operation="factor-icir", method="POST", path="/quant/calIcr/",
                required_scopes=["strategy:factor:run"],
                billing_notice="收费操作：预留 5 算力，按任务结算；失败或取消自动退还（扣 0 算力）。",
                parameters=payload,
            )

    api_key: str | None = None
    active_idem_key: str | None = None
    try:
        if args.command == "export-report":
            validate_report_id(args.report_id)
            validate_export_path(args.output, args.format)
        if args.command == "export-extract-csv":
            validate_csv_export_path(args.output, task_id=args.task_id)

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

        def call_bytes(
            method: str,
            path: str,
            *,
            accept: str = "*/*",
            timeout: float | None = None,
        ) -> tuple[bytes, str, str | None]:
            return http_request_bytes(
                method,
                path,
                base_url=base_url,
                api_key=api_key or "",
                auth_scheme=auth_scheme,
                accept=accept,
                timeout=timeout if timeout is not None else EXPORT_DEFAULT_TIMEOUT_SECONDS,
                opener=opener,
            )

        def do_export(
            report_id: str,
            fmt: str,
            output_path: str,
            *,
            prefetched_markdown: str | None = None,
            timeout: float | None = None,
        ) -> dict[str, Any]:
            clean_rid = validate_report_id(report_id)
            norm_fmt, target_path = validate_export_path(output_path, fmt)
            safe_rid = urllib.parse.quote(clean_rid, safe="")
            spec = EXPORT_FORMAT_SPECS[norm_fmt]
            if norm_fmt == "markdown":
                if prefetched_markdown is not None:
                    md_text = unwrap_artifact_refs(prefetched_markdown)
                else:
                    detail = _unwrap_data(call("GET", spec["path"].format(report_id=safe_rid), timeout=timeout))
                    raw_body = detail.get("final_result") or detail.get("markdown") or detail.get("content") or ""
                    cards = detail.get("cards") if isinstance(detail.get("cards"), list) else []
                    md_text, _ = expand_report_cards(str(raw_body), cards)
                    md_text = unwrap_artifact_refs(md_text)
                data_bytes = md_text.encode("utf-8")
            else:
                data_bytes, _, _ = call_bytes(
                    "GET",
                    spec["path"].format(report_id=safe_rid),
                    accept=spec["accept"],
                    timeout=timeout,
                )
                verify_export_magic(data_bytes, norm_fmt)
            written = atomic_write_bytes(target_path, data_bytes)
            summary = f"完整完成：已导出报告 {clean_rid} 为 {norm_fmt.upper()} 至 {target_path}（{written} 字节，0 额外算力）。"
            return {
                "status_summary": summary,
                "report_id": clean_rid,
                "format": norm_fmt,
                "output_path": str(target_path),
                "bytes_written": written,
            }

        def hydrate_report_job(job_in: Mapping[str, Any], tid: str) -> dict[str, Any]:
            job_out = dict(job_in)
            report_id = str(job_out.get("report_id") or "").strip()
            saved_to_report = job_out.get("saved_to_report")
            if saved_to_report is not False:
                if not report_id and tid:
                    try:
                        rep_list_resp = call("GET", "/zhiqiaoAgent/api/reports", query_params={"limit": 20})
                        rep_list = rep_list_resp.get("data") if isinstance(rep_list_resp.get("data"), list) else []
                        for item in rep_list:
                            if isinstance(item, Mapping) and str(item.get("task_id") or "").strip() == tid:
                                cand = str(item.get("report_id") or "").strip()
                                if cand:
                                    report_id = cand
                                    break
                    except Exception:
                        pass
                if report_id:
                    job_out["report_id"] = report_id
                    try:
                        safe_rid = urllib.parse.quote(validate_report_id(report_id), safe="")
                        detail = _unwrap_data(call("GET", f"/zhiqiaoAgent/api/reports/{safe_rid}"))
                        raw_body = detail.get("final_result") or detail.get("markdown") or detail.get("content") or ""
                        cards = detail.get("cards") if isinstance(detail.get("cards"), list) else []
                        if raw_body:
                            expanded, replaced_cnt = expand_report_cards(str(raw_body), cards)
                            job_out["final_result"] = expanded
                            job_out["expanded_cards_count"] = replaced_cnt
                        if cards:
                            if job_out.get("expanded_cards_count", 0) > 0:
                                job_out.pop("cards", None)
                                job_out["card_count"] = len(cards)
                                job_out["cards_inlined"] = True
                            else:
                                job_out["cards"] = cards
                                job_out["card_count"] = len(cards)
                                job_out["cards_inlined"] = False
                        if isinstance(detail.get("quota_consumed"), Mapping) and not job_out.get("quota_consumed"):
                            job_out["quota_consumed"] = dict(detail["quota_consumed"])
                        if isinstance(detail.get("artifacts"), list) and not job_out.get("artifacts"):
                            job_out["artifacts"] = detail["artifacts"]
                    except Exception:
                        pass
            if "expanded_cards_count" not in job_out:
                raw_body = job_out.get("final_result") or job_out.get("markdown") or job_out.get("content") or ""
                cards = job_out.get("cards") if isinstance(job_out.get("cards"), list) else []
                if raw_body and ("[[CARD:" in str(raw_body) or "[[artifact:" in str(raw_body).lower()):
                    expanded, replaced_cnt = expand_report_cards(str(raw_body), cards)
                    job_out["final_result"] = expanded
                    job_out["expanded_cards_count"] = replaced_cnt
                    if cards and replaced_cnt > 0:
                        job_out.pop("cards", None)
                        job_out["card_count"] = len(cards)
                        job_out["cards_inlined"] = True
            return job_out

        if args.command == "balance":
            data = _unwrap_data(call("GET", "/vip/open/balance", timeout=args.timeout))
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
            return 0, {
                "status_summary": status_summary,
                "quota_summary": build_quota_summary(mode="free"),
                "ok": True,
                "operation": "balance",
                "data": data,
                "attribution": build_attribution(),
            }

        if args.command == "list-catalog":
            params: dict[str, Any] = {}
            if args.keyword and args.keyword.strip():
                params["keyword"] = args.keyword.strip()
            if args.category and args.category.strip():
                params["category"] = args.category.strip()
            if args.stype and args.stype.strip():
                params["stype"] = args.stype.strip()
            if args.limit is not None:
                params["limit"] = args.limit
            elif params:
                params["limit"] = 20

            data = _unwrap_data(call("GET", "/quant/data/catalog/", query_params=params or None, timeout=args.timeout))
            items = data.get("items") if isinstance(data.get("items"), list) else []
            if items:
                items = rerank_catalog_items(items, keyword=args.keyword, stype=args.stype)
                data = {**data, "items": items}
            categories = data.get("categories") if isinstance(data.get("categories"), list) else []

            sample_item: Mapping[str, Any] | None = None
            for it in items:
                if isinstance(it, Mapping) and str(it.get("stype") or "").strip().lower() == "microscopic":
                    sample_item = it
                    break
            if sample_item is None and items and isinstance(items[0], Mapping):
                sample_item = items[0]

            sample_id = str(sample_item.get("id6") or sample_item.get("id") or "").strip() if sample_item else ""
            sample_stype = str(sample_item.get("stype") or "").strip().lower() if sample_item else ""
            code_format_hint = "A股代码如 600519.SH / 000858.SZ，指数如 000016.SH"
            if sample_id:
                if sample_stype == "macroscopic":
                    query_example = f"python3 scripts/zhiqiao_api.py query-data --ids {sample_id} --start 2025-01-02 --end 2025-01-10"
                else:
                    query_example = f"python3 scripts/zhiqiao_api.py query-data --ids {sample_id} --start 2025-01-02 --end 2025-01-10 --codes 600519.SH"
            else:
                query_example = "python3 scripts/zhiqiao_api.py list-catalog --keyword 收盘价 --limit 10"
            if items:
                hint_suffix = (
                    f"（示例 id6={sample_id}，宏观指标无需传 --codes）"
                    if sample_id and sample_stype == "macroscopic"
                    else (f"（示例 id6={sample_id}，代码格式：{code_format_hint}）" if sample_id else "")
                )
                status_summary = f"完整完成：匹配到 {len(items)} 个指标{hint_suffix}。"
            elif categories:
                total_cnt = sum(int(c.get("count") or 0) for c in categories if isinstance(c, Mapping))
                status_summary = f"完整完成：共 {len(categories)} 个一级数据大类（累计 {total_cnt} 个指标）；可传 --keyword/--category/--stype 检索公开 id6。"
            else:
                status_summary = "无可用数据：未匹配到目录条目，请调整 --keyword/--category 后重试。"
            return 0, {
                "status_summary": status_summary,
                "quota_summary": build_quota_summary(mode="free"),
                "ok": True,
                "operation": "list-catalog",
                "code_format_hint": code_format_hint,
                "query_example": query_example,
                "data": data,
                "attribution": build_attribution(),
            }

        if args.command == "list-strategies":
            data = _unwrap_data(call("POST", "/quant/listStrategiesBySession/", json_body={}, timeout=args.timeout))
            raw_items = data.get("strategies") or data.get("items") or data.get("list") or data.get("result") or []
            items = raw_items if isinstance(raw_items, list) else []
            status_summary = (
                f"完整完成：返回 {len(items)} 条策略配置（免费只读）。"
                if items
                else "无可用数据：当前账号暂无已保存策略（免费只读）。"
            )
            return 0, {
                "status_summary": status_summary,
                "quota_summary": build_quota_summary(mode="free"),
                "ok": True,
                "operation": "list-strategies",
                "data": data,
                "attribution": build_attribution(),
            }

        if args.command == "load-strategy":
            clean_id501 = str(args.id501 or "").strip()
            if not clean_id501:
                raise CliError("validation_error", "INVALID_ID501", "id501 不能为空。")
            level = validate_detail_level(args.detail_level)
            data = _unwrap_data(call("POST", "/quant/loadStrategy/", json_body={"id501": clean_id501}, timeout=args.timeout))
            slimmed = slim_strategy_detail(data, level)
            name = str(data.get("name") or data.get("strategy_name") or data.get("title") or "").strip()
            name_part = f"，名称：{name}" if name else ""
            status_summary = f"完整完成：已读取策略详情（id501={clean_id501}{name_part}）（免费只读）。"
            return 0, {
                "status_summary": status_summary,
                "quota_summary": build_quota_summary(mode="free"),
                "ok": True,
                "operation": "load-strategy",
                "detail_level": level,
                "data": slimmed,
                "attribution": build_attribution(),
            }

        if args.command == "backtest-history":
            if args.page < 1 or not (1 <= args.page_size <= 100):
                raise CliError("validation_error", "INVALID_PAGE_ARGS", "page 须 >= 1，page-size 须在 1~100 之间。")
            data = _unwrap_data(
                call("POST", "/quant/backtest/history/list/", json_body={"page": args.page, "page_size": args.page_size}, timeout=args.timeout)
            )
            raw_items = data.get("items") or data.get("list") or data.get("records") or data.get("result") or []
            items = raw_items if isinstance(raw_items, list) else []
            total = data.get("total")
            if items:
                total_part = f"（共 {total} 条）" if total is not None else ""
                status_summary = f"完整完成：第 {args.page} 页返回 {len(items)} 条回测历史{total_part}（免费只读）。"
            else:
                status_summary = f"无可用数据：第 {args.page} 页无回测历史记录（免费只读）。"
            return 0, {
                "status_summary": status_summary,
                "quota_summary": build_quota_summary(mode="free"),
                "ok": True,
                "operation": "backtest-history",
                "data": data,
                "attribution": build_attribution(),
            }

        if args.command == "backtest-detail":
            clean_tid = str(args.task_id or "").strip()
            if not clean_tid:
                raise CliError("validation_error", "INVALID_TASK_ID", "task-id 不能为空。")
            level = validate_detail_level(args.detail_level)
            data = _unwrap_data(call("POST", "/quant/backtest/history/detail/", json_body={"task_id": clean_tid}, timeout=args.timeout))
            metrics = _extract_backtest_metrics(data)
            status_summary = _summarize_backtest_detail(clean_tid, data)
            slimmed = slim_backtest_detail(data, level)
            return 0, {
                "status_summary": status_summary,
                "metrics_summary": metrics,
                "quota_summary": build_quota_summary(mode="free"),
                "ok": True,
                "operation": "backtest-detail",
                "detail_level": level,
                "data": slimmed,
                "attribution": build_attribution(),
            }

        if args.command == "factor-icir-progress":
            clean_tid = str(args.task_id or "").strip()
            if not clean_tid:
                raise CliError("validation_error", "INVALID_TASK_ID", "task-id 不能为空。")
            level = validate_detail_level(args.detail_level)
            data = _unwrap_data(call("POST", "/quant/calIcr/progress/", json_body={"task_id": clean_tid}, timeout=args.timeout))
            p_status = str(data.get("status") or "").strip().lower()
            if p_status in {"done", "succeeded", "completed"}:
                final_data = {"task_id": clean_tid, **data, "status": "done"}
                billing = build_billing_summary(final_data, default_search_zero=True)
                billing_out = _format_icir_billing_output(billing)
                quota_summary = build_quota_summary(final_data, billing, mode="historical", is_status_query=True)
                status_summary = _summarize_factor_icir(final_data, billing, is_status_query=True)
                slimmed = slim_factor_icir(final_data, level)
                return 0, {
                    "status_summary": status_summary,
                    "billing_summary": billing_out,
                    "quota_summary": quota_summary,
                    "ok": True,
                    "operation": "factor-icir-progress",
                    "task_id": clean_tid,
                    "status": "done",
                    "detail_level": level,
                    "data": slimmed,
                    "attribution": build_attribution(),
                }
            if p_status in {"running", "pending", "queued"}:
                status_summary = f"执行中：因子 IC/IR 任务（task_id={clean_tid}）当前状态：{p_status}（免费只读，请稍后重试）。"
                quota_summary = build_quota_summary(data, mode="free")
            elif p_status == "expired":
                status_summary = (
                    f"状态已过期或待确认：因子 IC/IR 任务（task_id={clean_tid}）未查到有效结果（免费只读，本次查询扣 0）。"
                    "若刚执行过取消，请勿盲目重提，请先核对任务状态或算力余额后再决定是否发起新任务。"
                )
                quota_summary = build_quota_summary(data, mode="free")
            elif p_status == "not_found":
                status_summary = f"任务不存在：未找到因子 IC/IR 任务（task_id={clean_tid}），可能不存在或已清理（免费只读）。"
                quota_summary = build_quota_summary(data, mode="free")
            elif p_status in {"cancelled", "stopped"}:
                err_detail = str(data.get("error") or data.get("message") or "").strip()
                err_part = f"（{redact_secrets(err_detail, api_key)}）" if err_detail else ""
                status_summary = (
                    f"已取消：因子 IC/IR 任务（task_id={clean_tid}）状态为 {p_status}{err_part}，"
                    "预占算力已退回或正在异步退回（本次查询扣 0）；如需重新计算请确认后再发起新任务。"
                )
                quota_summary = build_quota_summary(data, mode="refunded")
            elif p_status in {"failed", "error"}:
                err_detail = str(data.get("error") or data.get("message") or "").strip()
                err_part = f"（{redact_secrets(err_detail, api_key)}）" if err_detail else ""
                fail_bill = build_billing_summary(data, default_search_zero=True)
                hist_cost = fail_bill.get("total_quota")
                if isinstance(hist_cost, int) and not isinstance(hist_cost, bool) and hist_cost > 0:
                    refund_note = f"历史记录扣 {hist_cost} 算力（本次查询扣 0）"
                    quota_summary = build_quota_summary(data, fail_bill, mode="historical", is_status_query=True)
                else:
                    refund_note = "预占算力已退回或将异步退回（本次查询扣 0）"
                    quota_summary = build_quota_summary(data, fail_bill, mode="refunded")
                status_summary = f"任务失败：因子 IC/IR 任务（task_id={clean_tid}）状态为 {p_status}{err_part}，{refund_note}（免费只读）。"
            elif not p_status:
                status_summary = f"状态未知：服务端未返回因子 IC/IR 任务（task_id={clean_tid}）的状态字段，请核对 task_id 或稍后重试（免费只读）。"
                quota_summary = build_quota_summary(data, mode="free")
            else:
                status_summary = f"因子 IC/IR 任务（task_id={clean_tid}）当前状态：{p_status}（免费只读）。"
                quota_summary = build_quota_summary(data, mode="free")
            return 0, {
                "status_summary": status_summary,
                "quota_summary": quota_summary,
                "ok": True,
                "operation": "factor-icir-progress",
                "task_id": clean_tid,
                "status": p_status or "unknown",
                "data": {"task_id": clean_tid, **data},
                "attribution": build_attribution(),
            }

        if args.command == "stop-factor-icir":
            clean_tid = str(args.task_id or "").strip()
            if not clean_tid:
                raise CliError("validation_error", "INVALID_TASK_ID", "task-id 不能为空。")
            data = _unwrap_data(call("POST", "/quant/calIcr/stop/", json_body={"task_id": clean_tid}, timeout=args.timeout))
            status_summary = _summarize_stop_factor_icir(clean_tid, data, api_key)
            stop_st = str(data.get("status") or "").strip().lower()
            has_refund_triplet = (
                _pick_quota_int(data, "reserved", "quota_reserved", "released", "quota_released", "refunded") is not None
            )
            if (data.get("cancelled") is True or stop_st in {"cancelled", "stopped"}) and has_refund_triplet:
                quota_summary = build_quota_summary(data, mode="refunded")
            else:
                quota_summary = build_quota_summary(data, mode="free")
            return 0, {
                "status_summary": status_summary,
                "quota_summary": quota_summary,
                "ok": True,
                "operation": "stop-factor-icir",
                "task_id": clean_tid,
                "data": {"task_id": clean_tid, **data},
                "attribution": build_attribution(),
            }

        if args.command == "factor-icir":
            level = validate_detail_level(args.detail_level)
            active_idem_key = (args.idempotency_key or "").strip() or str(uuid.uuid4())
            resp = call("POST", "/quant/calIcr/", json_body=payload, idempotent=True, idempotency_key=active_idem_key)
            data = _unwrap_data(resp)
            status = str(data.get("status") or "").strip().lower()
            if status in {"done", "succeeded", "completed"} or (not status and isinstance(data.get("summary"), Mapping)):
                final_data = {**data, "status": "done"}
                billing = build_billing_summary(final_data, default_search_zero=True)
                billing_out = _format_icir_billing_output(billing)
                quota_summary = build_quota_summary(final_data, billing, mode="settled")
                status_summary = _summarize_factor_icir(final_data, billing)
                slimmed = slim_factor_icir(final_data, level)
                return 0, {
                    "status_summary": status_summary,
                    "billing_summary": billing_out,
                    "quota_summary": quota_summary,
                    "ok": True,
                    "operation": "factor-icir",
                    "task_id": str(final_data.get("task_id") or ""),
                    "idempotency_key": active_idem_key,
                    "status": "done",
                    "detail_level": level,
                    "data": slimmed,
                    "attribution": build_attribution(),
                }
            if status in {"failed", "cancelled", "stopped", "expired", "error"}:
                f_tid = str(data.get("task_id") or "").strip()
                f_summary, f_quota = _build_icir_terminal_failure_payload(f_tid, status, data, api_key)
                return 1, {
                    "status_summary": f_summary,
                    "quota_summary": f_quota,
                    "ok": False,
                    "operation": "factor-icir",
                    "category": "job_failed",
                    "task_id": f_tid,
                    "status": status,
                    "message": f_summary,
                    "data": data,
                }

            task_id = str(data.get("task_id") or data.get("job_id") or "").strip()
            if not task_id:
                raise CliError("http_error", "MISSING_TASK_ID", "发起因子 IC/IR 接口未返回 task_id。")

            poll_path = "/quant/calIcr/progress/"
            stop_path = "/quant/calIcr/stop/"

            if args.no_wait:
                init_status = status or "pending"
                pending_summary = _summarize_factor_icir({"status": init_status, "task_id": task_id}, {})
                return 0, {
                    "status_summary": pending_summary,
                    "quota_summary": build_quota_summary(data, mode="reserved_pending"),
                    "ok": True,
                    "operation": "factor-icir",
                    "task_id": task_id,
                    "idempotency_key": active_idem_key,
                    "status": init_status,
                    "poll_path": poll_path,
                    "stop_path": stop_path,
                    "hint": (
                        f"请凭 task_id={task_id} 免费执行 factor-icir-progress --task-id {task_id} 查询进度，"
                        f"或执行 stop-factor-icir --task-id {task_id} 取消（扣 0 算力）；严禁重发创建请求。"
                    ),
                    "data": data,
                    "attribution": build_attribution(),
                }

            poll_interval = args.poll_interval if args.poll_interval is not None else _read_env_float(
                "ZHIQIAO_JOB_POLL_INTERVAL_SECONDS", "ZHIQIAO_OPEN_JOB_POLL_INTERVAL_SECONDS", DEFAULT_POLL_INTERVAL_SECONDS
            )
            poll_timeout = args.timeout if args.timeout is not None else _read_env_float(
                "ZHIQIAO_JOB_TIMEOUT_SECONDS", "ZHIQIAO_OPEN_JOB_TIMEOUT_SECONDS", DEFAULT_POLL_TIMEOUT_SECONDS
            )
            deadline = monotonic_fn() + poll_timeout
            try:
                while monotonic_fn() < deadline:
                    prog = _unwrap_data(call("POST", poll_path, json_body={"task_id": task_id}))
                    p_status = str(prog.get("status") or "").strip().lower()
                    if p_status in {"done", "succeeded", "completed"}:
                        final_data = {"task_id": task_id, **prog, "status": "done"}
                        billing = build_billing_summary(final_data, default_search_zero=True)
                        billing_out = _format_icir_billing_output(billing)
                        quota_summary = build_quota_summary(final_data, billing, mode="settled")
                        status_summary = _summarize_factor_icir(final_data, billing)
                        slimmed = slim_factor_icir(final_data, level)
                        return 0, {
                            "status_summary": status_summary,
                            "billing_summary": billing_out,
                            "quota_summary": quota_summary,
                            "ok": True,
                            "operation": "factor-icir",
                            "task_id": task_id,
                            "idempotency_key": active_idem_key,
                            "status": "done",
                            "detail_level": level,
                            "data": slimmed,
                            "attribution": build_attribution(),
                        }
                    if p_status in {"failed", "cancelled", "stopped", "expired", "error"}:
                        f_summary, f_quota = _build_icir_terminal_failure_payload(task_id, p_status, prog, api_key)
                        return 1, {
                            "status_summary": f_summary,
                            "quota_summary": f_quota,
                            "ok": False,
                            "operation": "factor-icir",
                            "category": "job_failed",
                            "task_id": task_id,
                            "status": p_status,
                            "message": f_summary,
                            "data": {"task_id": task_id, **prog},
                        }
                    sleep_fn(poll_interval)
            except CliError as exc:
                err = exc.to_dict(api_key)
                err.update({
                    "status_summary": _summarize_factor_icir(
                        {"status": "poll_error", "task_id": task_id, "error": err.get("message")},
                        {},
                    ),
                    "quota_summary": build_quota_summary(mode="reserved_pending"),
                    "operation": "factor-icir",
                    "status": "poll_error",
                    "task_id": task_id,
                    "poll_path": poll_path,
                    "stop_path": stop_path,
                    "hint": f"任务已创建（task_id={task_id}），轮询中途异常，严禁自动重发创建请求以防重复扣费；请凭 task_id 执行 factor-icir-progress 或 stop-factor-icir。",
                })
                return 1, err

            timeout_summary = _summarize_factor_icir({"status": "timeout", "task_id": task_id}, {})
            return 1, {
                "status_summary": timeout_summary,
                "quota_summary": build_quota_summary(mode="reserved_pending"),
                "ok": False,
                "operation": "factor-icir",
                "category": "timeout",
                "status": "timeout",
                "task_id": task_id,
                "poll_path": poll_path,
                "stop_path": stop_path,
                "message": "轮询因子 IC/IR 任务超时；任务可能仍在服务端执行，严禁自动重发创建请求以防重复扣费。",
                "hint": f"请凭 task_id={task_id} 免费执行 factor-icir-progress 获取最新进度，或执行 stop-factor-icir 取消（取消退还预留算力，扣 0）。",
            }

        if args.command == "query-data":
            active_idem_key = (args.idempotency_key or "").strip() or str(uuid.uuid4())
            resp = call("POST", "/quant/data/query/", json_body=payload, idempotent=True, idempotency_key=active_idem_key, timeout=args.timeout)
            data = _unwrap_data(resp)
            req_codes = payload.get("codes") if isinstance(payload.get("codes"), list) else None
            mc_info = extract_missing_codes_info(data, requested_codes=req_codes)
            slimmed = slim_query_data(data, max_rows_preview=args.max_rows_preview)
            slimmed, stocks = enrich_query_data_code_names(slimmed)
            billing = build_billing_summary(data, default_search_zero=True)
            unit_note = detect_decimal_ratio_unit_note(slimmed)
            status_summary = _summarize_query_data(
                slimmed,
                billing,
                unit_note=unit_note,
                requested_codes=req_codes,
                missing_codes_info=mc_info,
                stocks=stocks,
            )
            out_q: dict[str, Any] = {
                "status_summary": status_summary,
                "billing_summary": billing,
                "quota_summary": build_quota_summary(data, billing, mode="settled"),
                "ok": True,
                "operation": "query-data",
                "idempotency_key": active_idem_key,
                "truncated": slimmed["truncated"],
                "returned_rows": slimmed["returned_rows"],
                "total_rows": slimmed["total_rows"],
                "data": slimmed,
                "attribution": build_attribution(),
            }
            if unit_note:
                out_q["unit_note"] = unit_note
            return 0, out_q

        if args.command == "extract-data":
            active_idem_key = (args.idempotency_key or "").strip() or str(uuid.uuid4())
            ext_timeout = args.timeout if args.timeout is not None else EXTRACT_DEFAULT_TIMEOUT_SECONDS
            resp = call("POST", "/zhiqiaoAgent/api/data/extract", json_body=payload, idempotent=True, idempotency_key=active_idem_key, timeout=ext_timeout)
            data = _unwrap_data(resp)
            billing = build_billing_summary(data, default_search_zero=True)
            unit_note = detect_decimal_ratio_unit_note(data)
            status_summary = _summarize_extract_data(data, billing, unit_note=unit_note)
            out_e: dict[str, Any] = {
                "status_summary": status_summary,
                "billing_summary": billing,
                "quota_summary": build_quota_summary(data, billing, mode="settled"),
                "ok": True,
                "operation": "extract-data",
                "idempotency_key": active_idem_key,
                "data": data,
                "attribution": build_attribution(),
            }
            meta = data.get("meta") if isinstance(data.get("meta"), Mapping) else {}
            for passthrough_key in ("quota_cost", "storage_tier", "export_url"):
                val = data.get(passthrough_key)
                if val is None:
                    val = meta.get(passthrough_key)
                if val is not None:
                    out_e[passthrough_key] = val
            if unit_note:
                out_e["unit_note"] = unit_note
            return 0, out_e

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
            nested = resp.get("data") if isinstance(resp.get("data"), Mapping) else {}
            raw_rows = (
                resp.get("rows")
                or resp.get("results")
                or resp.get("items")
                or nested.get("rows")
                or nested.get("results")
                or nested.get("items")
                or []
            )
            rows_cnt = len(raw_rows) if isinstance(raw_rows, list) else 0
            total_rows = resp.get("total_rows") if resp.get("total_rows") is not None else (
                resp.get("total") if resp.get("total") is not None else (
                    nested.get("total_rows") if nested.get("total_rows") is not None else nested.get("total")
                )
            )
            total_part = f"，共 {total_rows} 行" if total_rows is not None else ""
            if rows_cnt > 0:
                status_summary = f"完整完成：第 {args.page} 页返回 {rows_cnt} 行取数明细（task_id={args.task_id}{total_part}，免费只读）。"
            elif total_rows is not None and total_rows > 0:
                status_summary = f"完整完成：已获取第 {args.page} 页取数明细（task_id={args.task_id}{total_part}，免费只读）。"
            else:
                status_summary = f"无可用数据：第 {args.page} 页无更多取数明细（task_id={args.task_id}，免费只读）。"
            status_summary = append_actual_date_to_summary(status_summary, resp)
            return 0, {
                "status_summary": status_summary,
                "quota_summary": build_quota_summary(mode="free"),
                "ok": True,
                "operation": "get-extract-detail",
                "data": resp,
                "attribution": build_attribution(),
            }

        if args.command == "export-extract-csv":
            clean_tid = validate_task_id(args.task_id)
            target_path = validate_csv_export_path(args.output, task_id=clean_tid)
            safe_tid = urllib.parse.quote(clean_tid, safe="")
            params: dict[str, Any] = {"format": "csv"}
            if args.round != 1:
                params["round"] = args.round
            if args.task_index != 0:
                params["task_index"] = args.task_index
            if args.item_key:
                params["item_key"] = args.item_key
            bytes_written, _, _ = http_stream_to_file(
                "GET",
                f"/zhiqiaoAgent/api/task/{safe_tid}/extract_detail/export",
                target_path,
                base_url=base_url,
                api_key=api_key or "",
                auth_scheme=auth_scheme,
                query_params=params,
                accept="text/csv, application/json",
                timeout=args.timeout if args.timeout is not None else EXPORT_DEFAULT_TIMEOUT_SECONDS,
                opener=opener,
            )
            summary_info = summarize_csv_file(target_path, preview_limit=CSV_PREVIEW_MAX_ROWS)
            total_rows = summary_info["total_rows"]
            columns = summary_info["columns"]
            preview_rows = summary_info["preview_rows"]
            status_summary = (
                f"完整完成：已导出全量 CSV（task_id={clean_tid}，共 {total_rows} 行 × {len(columns)} 列，"
                f"预览前 {len(preview_rows)} 行防上下文撑爆）至 {target_path}（{bytes_written} 字节，0 额外算力）。"
            )
            return 0, {
                "status_summary": status_summary,
                "ok": True,
                "operation": "export-extract-csv",
                "task_id": clean_tid,
                "saved_path": str(target_path),
                "output_path": str(target_path),
                "bytes_written": bytes_written,
                "total_rows": total_rows,
                "columns": columns,
                "preview_rows": preview_rows,
                "truncated": summary_info["truncated"],
                "quota_cost": 0,
                "quota_summary": build_quota_summary(mode="free"),
                "attribution": build_attribution(),
            }

        if args.command == "export-report":
            exp = do_export(args.report_id, args.format, args.output, timeout=args.timeout)
            return 0, {
                "status_summary": exp["status_summary"],
                "quota_summary": build_quota_summary(mode="free"),
                "ok": True,
                "operation": "export-report",
                **exp,
                "attribution": build_attribution(),
            }

        if args.command == "list-reports":
            if isinstance(args.limit, bool) or not isinstance(args.limit, int) or args.limit < 1 or args.limit > 200:
                raise CliError("validation_error", "INVALID_LIMIT", "limit 必须为 1~200 之间的整数。")
            resp = call("GET", "/zhiqiaoAgent/api/reports", query_params={"limit": args.limit}, timeout=args.timeout)
            raw_items = (
                resp.get("data")
                if isinstance(resp.get("data"), list)
                else (
                    resp.get("reports")
                    if isinstance(resp.get("reports"), list)
                    else (resp.get("items") if isinstance(resp.get("items"), list) else [])
                )
            )
            reports = slim_reports_list(raw_items)
            if reports:
                status_summary = f"完整完成：返回 {len(reports)} 条历史报告摘要（limit={args.limit}，免费只读）。"
            else:
                status_summary = f"无可用数据：暂无历史报告记录（limit={args.limit}，免费只读）。"
            return 0, {
                "status_summary": status_summary,
                "quota_summary": build_quota_summary(mode="free"),
                "ok": True,
                "operation": "list-reports",
                "count": len(reports),
                "limit": args.limit,
                "reports": reports,
                "attribution": build_attribution(),
            }

        if args.command in {"agent-status", "report-status"}:
            clean_tid = str(args.task_id or "").strip()
            if not clean_tid:
                raise CliError("validation_error", "INVALID_TASK_ID", "task-id 不能为空。")
            safe_tid = urllib.parse.quote(clean_tid, safe="")
            job = _unwrap_data(call("GET", f"/zhiqiaoAgent/api/task/{safe_tid}/status", timeout=args.timeout))
            job.setdefault("task_id", clean_tid)
            status = str(job.get("status") or "").strip().lower()
            if status in TERMINAL_SUCCESS_STATES:
                hydrated = hydrate_report_job(job, clean_tid)
                billing = build_billing_summary(hydrated)
                execution_summary = build_execution_summary(hydrated)
                projected = project_agent_task_payload(
                    hydrated,
                    include_full_text=args.include_full_text,
                    is_terminal_success=True,
                )
                status_summary = _summarize_report(
                    hydrated,
                    billing,
                    is_status_query=True,
                    extract_details=projected.get("extract_details"),
                )
                out_st: dict[str, Any] = {
                    "status_summary": status_summary,
                    "billing_summary": billing,
                    "quota_summary": build_quota_summary(hydrated, billing, mode="historical", is_status_query=True),
                    "execution_summary": execution_summary,
                    "ok": True,
                    "operation": args.command,
                    "task_id": clean_tid,
                    "status": status,
                    "data": projected,
                    "attribution": build_attribution(),
                }
                if hydrated.get("report_id") and hydrated.get("saved_to_report") is not False:
                    out_st["report_id"] = str(hydrated["report_id"])
                return 0, out_st
            execution_summary = build_execution_summary(job)
            projected = project_agent_task_payload(job, is_terminal_success=False)
            if status in TERMINAL_FAILURE_STATES:
                fail_bill = build_billing_summary(job)
                hist_cost = fail_bill.get("total_quota")
                if isinstance(hist_cost, int) and not isinstance(hist_cost, bool) and hist_cost > 0:
                    fail_quota_summary = build_quota_summary(job, fail_bill, mode="historical", is_status_query=True)
                else:
                    fail_quota_summary = build_quota_summary(job, fail_bill, mode="refunded")
                return 0, {
                    "status_summary": f"任务失败：智桥投研智能体任务 {clean_tid} 状态为 {status}（免费查询）。",
                    "quota_summary": fail_quota_summary,
                    "execution_summary": execution_summary,
                    "ok": True,
                    "operation": args.command,
                    "task_id": clean_tid,
                    "status": status,
                    "data": projected,
                    "attribution": build_attribution(),
                }
            return 0, {
                "status_summary": f"执行中：智桥投研智能体任务 {clean_tid} 当前状态为 {status or 'running'}（免费查询，请稍后重试 agent-status）。",
                "quota_summary": build_quota_summary(job, mode="free"),
                "execution_summary": execution_summary,
                "ok": True,
                "operation": args.command,
                "task_id": clean_tid,
                "status": status or "running",
                "data": projected,
                "attribution": build_attribution(),
            }

        if args.command in {"ask", "generate-report"}:
            active_conv_id = clean_conv_id or generate_conversation_id()
            payload["conversation_id"] = active_conv_id
            active_idem_key = (args.idempotency_key or "").strip() or str(uuid.uuid4())
            accepted = call("POST", "/zhiqiaoAgent/api/task/create", json_body=payload, idempotent=True, idempotency_key=active_idem_key)
            accepted_data = _unwrap_data(accepted)
            task_id = accepted_data.get("task_id") or accepted_data.get("job_id")
            if not isinstance(task_id, str) or not task_id:
                raise CliError("http_error", "MISSING_TASK_ID", "创建智能体任务接口未返回 task_id。")

            safe_tid = urllib.parse.quote(task_id, safe="")
            status_path = f"/zhiqiaoAgent/api/task/{safe_tid}/status"

            if args.no_wait:
                init_status = str(accepted_data.get("status") or "pending")
                projected_init = project_agent_task_payload(accepted_data, is_terminal_success=False)
                return 0, {
                    "status_summary": f"已创建：智桥金融投研智能体任务已提交（task_id={task_id}，当前状态={init_status}）；请免费执行 agent-status 查询进度，严禁重发创建请求。",
                    "ok": True, "operation": args.command, "task_id": task_id,
                    "conversation_id": active_conv_id,
                    "conversation_tip": CONVERSATION_TIP,
                    "quota_summary": build_quota_summary(accepted_data, mode="reserved_pending"),
                    "execution_summary": build_execution_summary({**accepted_data, "status": init_status}),
                    "idempotency_key": active_idem_key, "status": init_status,
                    "poll_path": status_path,
                    "hint": f"请使用 agent-status --task-id {task_id} 免费查询进度与结果，切勿重复执行 ask。",
                    "data": projected_init, "attribution": build_attribution(),
                }

            poll_interval = args.poll_interval if args.poll_interval is not None else _read_env_float(
                "ZHIQIAO_JOB_POLL_INTERVAL_SECONDS", "ZHIQIAO_OPEN_JOB_POLL_INTERVAL_SECONDS", DEFAULT_POLL_INTERVAL_SECONDS
            )
            poll_timeout = args.timeout if args.timeout is not None else _read_env_float(
                "ZHIQIAO_JOB_TIMEOUT_SECONDS", "ZHIQIAO_OPEN_JOB_TIMEOUT_SECONDS", DEFAULT_POLL_TIMEOUT_SECONDS
            )
            deadline = monotonic_fn() + poll_timeout
            try:
                while monotonic_fn() < deadline:
                    job = _unwrap_data(call("GET", status_path))
                    status = str(job.get("status") or "").strip().lower()
                    if status in TERMINAL_SUCCESS_STATES:
                        job = hydrate_report_job(job, task_id)
                        report_id = str(job.get("report_id") or "").strip()
                        billing = build_billing_summary(job)
                        execution_summary = build_execution_summary(job)
                        export_info: dict[str, Any] | None = None
                        if args.export_format and args.output_path:
                            if _is_clarify_report_payload(job):
                                raise CliError("http_error", "NEEDS_CLARIFICATION", "本轮需进一步澄清，尚未生成报告文件，无法自动导出文件。")
                            if job.get("saved_to_report") is False:
                                raise CliError("http_error", "NO_REPORT_FILE", "本轮仅气泡答复，无报告文件，无法自动导出文件。")
                            if not report_id:
                                raise CliError("http_error", "MISSING_REPORT_ID", "本轮未返回 report_id，无可用报告文件，无法自动导出文件。")
                            cand_md = job.get("final_result") or job.get("markdown") or job.get("content") or ""
                            prefetched_md = str(cand_md) if (args.export_format == "markdown" and str(cand_md).strip()) else None
                            export_info = do_export(report_id, args.export_format, args.output_path, prefetched_markdown=prefetched_md)
                            job["export"] = export_info

                        job["conversation_id"] = active_conv_id
                        projected_job = project_agent_task_payload(
                            job,
                            include_full_text=args.include_full_text,
                            exported_file=str(export_info["output_path"]) if export_info else None,
                            is_terminal_success=True,
                        )
                        projected_job["conversation_id"] = active_conv_id
                        status_summary = _summarize_report(
                            job,
                            billing,
                            export_info=export_info,
                            extract_details=projected_job.get("extract_details"),
                        )
                        out_res: dict[str, Any] = {
                            "status_summary": status_summary,
                            "billing_summary": billing,
                            "quota_summary": build_quota_summary(job, billing, mode="settled"),
                            "execution_summary": execution_summary,
                            "conversation_id": active_conv_id,
                            "conversation_tip": CONVERSATION_TIP,
                            "ok": True,
                            "operation": args.command,
                            "task_id": task_id,
                            "idempotency_key": active_idem_key,
                            "status": status,
                            "data": projected_job,
                            "attribution": build_attribution(),
                        }
                        if report_id and job.get("saved_to_report") is not False:
                            out_res["report_id"] = report_id
                        if export_info:
                            out_res["export"] = export_info
                            out_res["exported_file"] = str(export_info["output_path"])
                        return 0, out_res
                    if status in TERMINAL_FAILURE_STATES:
                        return 1, {
                            "ok": False, "operation": args.command, "category": "job_failed", "task_id": task_id,
                            "conversation_id": active_conv_id,
                            "conversation_tip": CONVERSATION_TIP,
                            "quota_summary": build_quota_summary(job, mode="refunded"),
                            "execution_summary": build_execution_summary(job),
                            "status": status, "message": redact_secrets(str(job.get("error_message") or f"任务以失败状态结束：{status}"), api_key),
                            "data": project_agent_task_payload(job, is_terminal_success=False),
                        }
                    sleep_fn(poll_interval)
            except CliError as exc:
                err = exc.to_dict(api_key)
                err.update({
                    "operation": args.command, "status": "poll_error", "task_id": task_id,
                    "conversation_id": active_conv_id,
                    "conversation_tip": CONVERSATION_TIP,
                    "quota_summary": build_quota_summary(mode="reserved_pending"),
                    "execution_summary": build_execution_summary(
                        {"status": "poll_error", "task_id": task_id, "error_message": err.get("message")}
                    ),
                    "poll_path": status_path,
                    "hint": f"任务已创建（task_id={task_id}），轮询中途异常，严禁自动重发创建请求以防重复扣费；请免费执行 agent-status --task-id {task_id}。",
                })
                return 1, err

            return 1, {
                "ok": False, "operation": args.command, "category": "timeout", "status": "timeout",
                "task_id": task_id,
                "conversation_id": active_conv_id,
                "conversation_tip": CONVERSATION_TIP,
                "quota_summary": build_quota_summary(mode="reserved_pending"),
                "execution_summary": build_execution_summary({"status": "timeout", "task_id": task_id}),
                "poll_path": status_path,
                "message": "轮询任务超时；任务可能仍在服务端执行，严禁自动重发创建请求以防重复扣费。",
                "hint": f"请使用 agent-status --task-id {task_id} 免费获取最新进度与结果，切勿重复执行 ask。",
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


UPDATE_CHECK_TTL_SECONDS = 86400.0
UPDATE_CHECK_TIMEOUT_SECONDS = 1.5
UPDATE_CHECK_DOMESTIC_URL = "https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/llms.txt"
UPDATE_CHECK_GITHUB_URL = "https://raw.githubusercontent.com/Intellinex-zhiqiao/zhiqiao-skills/main/llms.txt"
UPDATE_CHECK_URLS: tuple[str, ...] = (UPDATE_CHECK_DOMESTIC_URL, UPDATE_CHECK_GITHUB_URL)
DISABLE_UPDATE_CHECK_ENV = "ZHIQIAO_DISABLE_UPDATE_CHECK"
UPDATE_ZIP_DOWNLOAD_URL = "https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/zhiqiao-skills.zip"
_UPDATE_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_UPDATE_KIT_VERSION_RE = re.compile(r"(?im)^\s*Kit-Version\s*:\s*v?(\d+\.\d+\.\d+)\s*$")
_UPDATE_NOTIFIED_VERSIONS: set[str] = set()


def default_update_cache_path() -> Path:
    return Path.home() / ".zhiqiao" / "update_check.json"


def is_update_check_disabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    raw = str(source.get(DISABLE_UPDATE_CHECK_ENV, "") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def parse_semver(version: str | None) -> tuple[int, int, int] | None:
    if not isinstance(version, str):
        return None
    m = _UPDATE_SEMVER_RE.fullmatch(version.strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def is_newer_version(remote: str | None, local: str | None) -> bool:
    r = parse_semver(remote)
    l = parse_semver(local)
    return bool(r is not None and l is not None and r > l)


def parse_kit_version(text: str) -> str | None:
    if not isinstance(text, str) or not text:
        return None
    m = _UPDATE_KIT_VERSION_RE.search(text)
    return m.group(1) if m else None


def build_update_notice(local_version: str, remote_version: str) -> str:
    return (
        f"检测到智桥开放套件（Zhiqiao Open Kit）新版本 v{remote_version}（当前 v{local_version}）。"
        "请先提醒用户并征得同意后再升级：git 仓库可执行 `git pull && pip install -U ./mcp-server`，"
        f"或重新下载国内免翻墙压缩包 {UPDATE_ZIP_DOWNLOAD_URL} "
        f"（设置 {DISABLE_UPDATE_CHECK_ENV}=1 可关闭提醒）。"
    )


def check_for_update_version(
    *,
    current_version: str = __version__,
    cache_path: Path | None = None,
    ttl_seconds: float = UPDATE_CHECK_TTL_SECONDS,
    timeout_seconds: float = UPDATE_CHECK_TIMEOUT_SECONDS,
    urls: tuple[str, ...] = UPDATE_CHECK_URLS,
    now_fn: Callable[[], float] = time.time,
    opener: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """24h 节流、1.5s 非阻塞、国内优先版本检测；永不抛异常、永不静默覆写本地代码。"""
    try:
        if is_update_check_disabled(env):
            return None, None
        now = float(now_fn())
        path = cache_path if cache_path is not None else default_update_cache_path()
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            cached = None
        if isinstance(cached, dict):
            checked_at = cached.get("checked_at")
            if isinstance(checked_at, (int, float)) and not isinstance(checked_at, bool):
                age = now - float(checked_at)
                if 0 <= age < ttl_seconds:
                    latest = cached.get("latest_version")
                    if isinstance(latest, str) and is_newer_version(latest, current_version):
                        return latest, build_update_notice(current_version, latest)
                    return None, None

        active_opener = urllib.request.urlopen if opener is None else opener
        latest_ver: str | None = None
        for url in urls:
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": f"zhiqiao-skills-cli/{current_version}", "Accept": "text/plain, */*"},
                    method="GET",
                )
                with active_opener(req, timeout=timeout_seconds) as resp:
                    try:
                        raw = resp.read(65536)
                    except TypeError:
                        raw = resp.read()
                text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
                parsed = parse_kit_version(text)
                if parsed is not None:
                    latest_ver = parsed
                    break
            except Exception:
                continue

        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"checked_at": now, "latest_version": latest_ver}, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass

        if latest_ver is not None and is_newer_version(latest_ver, current_version):
            return latest_ver, build_update_notice(current_version, latest_ver)
        return None, None
    except Exception:
        return None, None


def check_for_update(**kwargs: Any) -> str | None:
    _, notice = check_for_update_version(**kwargs)
    return notice


def reset_update_notice_state() -> None:
    _UPDATE_NOTIFIED_VERSIONS.clear()


def emit_update_notice_once(*, stream: Any = None, **kwargs: Any) -> str | None:
    """仅向 stderr 输出 1 行更新提醒（同进程去重），绝不污染 stdout JSON。"""
    try:
        remote_ver, notice = check_for_update_version(**kwargs)
        if not remote_ver or not notice:
            return None
        if remote_ver in _UPDATE_NOTIFIED_VERSIONS:
            return None
        _UPDATE_NOTIFIED_VERSIONS.add(remote_ver)
        target = sys.stderr if stream is None else stream
        target.write(f"[Zhiqiao Open Kit] {notice}\n")
        target.flush()
        return notice
    except Exception:
        return None


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    code, result = run_cli(argv)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    emit_update_notice_once()
    return code


if __name__ == "__main__":
    sys.exit(main())
