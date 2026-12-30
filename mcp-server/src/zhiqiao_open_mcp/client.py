"""直连智桥公网 API（https://api.zhiqiaocaijing.com）的异步客户端。"""

from __future__ import annotations

import asyncio
import csv
import datetime
import inspect
import os
import re
import tempfile
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Mapping

import httpx

from . import key_store

DEFAULT_BASE_URL = "https://api.zhiqiaocaijing.com"
TERMINAL_SUCCESS_STATES = {"succeeded", "completed", "partial"}
TERMINAL_FAILURE_STATES = {"failed", "cancelled", "expired"}
TERMINAL_JOB_STATES = TERMINAL_FAILURE_STATES
API_KEY_PREFIX = "sk-"
DEFAULT_AUTH_SCHEME = "x-api-key"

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


def is_dry_run_request(*, dry_run: bool = False, require_confirm: bool | None = None) -> bool:
    """判定是否为不扣费预演请求：仅显式传 dry_run=True 或 require_confirm=False 时返回 True。"""
    return bool(dry_run) or (require_confirm is False)


def build_attribution() -> dict[str, str]:
    """返回轻量数据源署名与官网轻引导元数据的独立副本（防止共享可变 dict 污染）。"""
    return {
        "source": ATTRIBUTION_SOURCE,
        "website": ATTRIBUTION_WEBSITE,
        "tip": ATTRIBUTION_TIP,
    }

_VALID_AUTH_SCHEMES = {"x-api-key", "bearer"}
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{4,}\b")
_REPORT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_CARD_ANCHOR_RE = re.compile(r"^[ \t]*\[\[CARD:(\d+)\]\][ \t]*$", re.MULTILINE)
_INT_STR_RE = re.compile(r"^-?\d+$")
_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")
_VALID_DETAIL_LEVELS = {"summary", "full"}
REPORT_PREVIEW_MAX_CHARS = 3000
CSV_PREVIEW_MAX_ROWS = 20

ProgressCallback = Callable[[float, float | None, str | None], Awaitable[None] | None]


def _redact_secrets(text: str, api_key: str | None = None) -> str:
    cleaned = str(text)
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    return _SK_TOKEN_RE.sub("[REDACTED]", cleaned)


redact_secrets = _redact_secrets


async def _invoke_progress_callback(
    cb: ProgressCallback | None,
    progress: float,
    total: float | None = None,
    message: str | None = None,
) -> None:
    """安全触发可选进度回调：回调异常静默捕获，严禁中断主流程。"""
    if cb is None:
        return
    try:
        res = cb(progress, total, message)
        if inspect.isawaitable(res):
            await res
    except Exception:
        pass


CONVERSATION_TIP = "下轮追问请携带此 conversation_id 以延续上下文"


def generate_conversation_id() -> str:
    """生成符合服务端安全字符约束（^[A-Za-z0-9_\\-]{1,64}$）的新会话 ID。"""
    return f"conv_{uuid.uuid4().hex[:16]}"


def validate_conversation_id(conversation_id: str | None) -> str | None:
    """严格校验可选 conversation_id：仅允许 ^[A-Za-z0-9_\\-]{1,64}$。"""
    if conversation_id is None:
        return None
    if not isinstance(conversation_id, str) or not _CONVERSATION_ID_RE.fullmatch(conversation_id):
        raise ValueError(
            "conversation_id 格式非法：仅允许 1~64 位字母、数字、下划线(_)或短横线(-)。"
        )
    return conversation_id


def validate_detail_level(detail_level: str) -> Literal["summary", "full"]:
    """校验 detail_level 仅允许 'summary' 或 'full'。"""
    if not isinstance(detail_level, str):
        raise ValueError("detail_level must be 'summary' or 'full'")
    norm = detail_level.strip().lower()
    if norm not in _VALID_DETAIL_LEVELS:
        raise ValueError(f"detail_level must be 'summary' or 'full', got {detail_level!r}")
    return norm  # type: ignore[return-value]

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


class GatewayError(RuntimeError):
    """开放平台客户端基础异常。"""


class ConfirmationRequiredError(GatewayError):
    """收费或写操作未获得明确确认。"""


class JobTimeoutError(GatewayError):
    """异步任务超过客户端等待上限。"""


class JobFailedError(GatewayError):
    """异步任务以非成功状态结束。"""

    def __init__(self, job: Mapping[str, Any]):
        self.job = dict(job)
        job_id = job.get("job_id") or job.get("task_id") or job.get("id") or "<unknown>"
        super().__init__(f"job {job_id} ended as {job.get('status')}")


class ApiError(GatewayError):
    """公网 API 返回的结构化错误（兼容 FastAPI / Flask / 通用三套错误体）。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        request_id: str | None = None,
        *,
        category: str = "http_error",
        retry_after: int | None = None,
        quota_code: int | None = None,
        task_id: str | None = None,
    ):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.request_id = request_id
        self.category = category
        self.retry_after = retry_after
        self.quota_code = quota_code
        self.task_id = task_id
        suffix = f" (task_id={task_id})" if task_id and task_id not in message else ""
        super().__init__(f"[{status_code} {category}] {code}: {message}{suffix}")


def _parse_retry_after(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        val = int(float(raw.strip()))
        return val if val >= 0 else None
    except ValueError:
        return None


def _classify_error(
    status_code: int, raw_code: str, message: str, quota_code: int | None
) -> str:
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
        if (
            lower in {"api_key_route_not_allowed", "delegated_route_not_allowed"}
            or "无权访问该路由" in msg_clean
        ):
            return "route_not_allowed"
        return "forbidden"
    if status_code == 422 or lower == "validation_error":
        return "validation_error"
    if status_code == 429 or lower in {
        "rate_limited",
        "daily_quota_exceeded",
        "exhausted",
        "quota_concurrency_limited",
    }:
        return "rate_limited"
    if (
        status_code == 503
        or lower in {
            "api_key_verify_unavailable",
            "quota_service_unavailable",
            "idempotency_unavailable",
            "idempotency_service_unavailable",
            "upstream_unavailable",
            "balance_service_unavailable",
        }
        or lower.endswith("_redis_unavailable")
    ):
        return "upstream_unavailable"
    if 300 <= status_code < 400:
        return "redirect_blocked"
    return "http_error"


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
    "date_range_too_large": "查询日期区间超限（DATE_RANGE_TOO_LARGE）：单次 query_data 含首尾最多支持 30 天，请缩短日期区间或分段查询。",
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
    "too_many_ids": "指标数量超限（too_many_ids）：单次 query_data 最多支持 10 个指标 id6，请分批查询。",
    "too_many_codes": "标的数量超限（too_many_codes）：单次 query_data 最多支持 20 只标的，全市场筛选请改用 extract_data。",
    "invalid_id6": "指标 ID 无效（invalid_id6）：请先调用 list_data_catalog 检索真实 16 位公开 id6。",
    "ip_denied": "当前出口 IP 不在 API Key 白名单内（ip_denied）：请在官网「开发者 / API Key」更新 IP 白名单。",
}


def _enrich_friendly_error_message(code: str, message: str, default_msg: str) -> str:
    """将生硬的纯英文错误码映射为带原因与建议的中文提示；已有明确中文消息时原样保留。"""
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
    """递归解包嵌套 dict/list 形式的错误字段，杜绝吐出原始 Python dict repr。"""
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

    # 先提取本层标量 code/error
    local_code: str | None = None
    for k in ("code", "error_code", "error"):
        val = node.get(k)
        if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val).strip():
            local_code = str(val).strip()
            break

    # 若 detail / error / message / msg / data 为嵌套容器，递归解包
    for nested_key in ("detail", "error", "message", "msg", "error_message", "data"):
        nested = node.get(nested_key)
        if nested is None:
            continue
        if isinstance(nested, Mapping):
            # data 仅在含错误相关键时解包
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

    # 标量 message 提取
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


def _extract_error_task_id(node: Any, *, depth: int = 0) -> str | None:
    """递归提取错误响应中的安全标量 task_id（兼容 detail.task_id 等嵌套结构，防注入与信息泄露）。"""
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
        sub_tid = _extract_error_task_id(nested, depth=depth + 1)
        if sub_tid:
            return sub_tid
    return None


def _extract_error_fields(
    status_code: int, body: Any
) -> tuple[str, str, int | None]:
    """解析公网服务的常见错误响应体（递归解包嵌套 dict，杜绝吐出 dict repr）：
    1. AI 服务（/zhiqiaoAgent）: {"detail": {"code", "message", "quota_code"}}、{"detail": "..."}、{"detail": [...]} 或 {"error": {"code", "message"}}
    2. 量化服务（/quant）: {"statusCode": 4xx/5xx, "data": {"error": "<code>", "message"?: "..."}}
    3. 通用扁平/嵌套格式: {"code": "...", "message": ...}
    """
    default_msg = f"HTTP {status_code}"
    if not isinstance(body, Mapping):
        return "HTTP_ERROR", default_msg, None

    code, message, quota_code = _unwrap_error_node(body, default_msg)
    final_code = (code or "HTTP_ERROR").strip() or "HTTP_ERROR"
    final_msg = _enrich_friendly_error_message(final_code, message or default_msg, default_msg)
    return final_code, final_msg, quota_code


@dataclass(frozen=True)
class PollConfig:
    interval_seconds: float = 1.0
    timeout_seconds: float = 300.0


def _read_env_float(primary: str, fallback: str, default: str) -> float:
    raw = os.getenv(primary) or os.getenv(fallback) or default
    return float(raw)


class ZhiqiaoOpenClient:
    """对公网直连请求组装、确认门、三套错误归一化和异步任务轮询做统一封装。

    - 默认基址：`https://api.zhiqiaocaijing.com`（支持 `ZHIQIAO_BASE_URL` / `ZHIQIAO_OPEN_BASE_URL`）。
    - 默认鉴权头：`X-Api-Key: <YOUR_ZHIQIAO_API_KEY>`（可选 `auth_scheme="bearer"` 发送 `Authorization: Bearer <YOUR_ZHIQIAO_API_KEY>`）。
    - API Key 读取优先级：显式参数 > 环境变量 `ZHIQIAO_API_KEY` > 旧环境变量 `ZHIQIAO_OPEN_API_KEY` > 本机加密保险箱；前缀要求 `sk-`。
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        auth_scheme: str | None = None,
        timeout_seconds: float | None = None,
        poll: PollConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if api_key is not None and api_key != "":
            resolved_key: str | None = api_key.strip()
        else:
            resolved_key, _, _ = key_store.resolve_api_key_with_source()
        if not resolved_key:
            raise ValueError(key_store.missing_api_key_guidance())
        try:
            self._api_key = key_store.validate_api_key(resolved_key)
        except key_store.InvalidApiKeyError as exc:
            raise ValueError(str(exc)) from None

        scheme = (
            auth_scheme
            or os.getenv("ZHIQIAO_AUTH_SCHEME")
            or DEFAULT_AUTH_SCHEME
        ).strip().lower()
        if scheme not in _VALID_AUTH_SCHEMES:
            raise ValueError(f"auth_scheme must be one of {sorted(_VALID_AUTH_SCHEMES)}")
        self.auth_scheme = scheme

        configured_url = (
            base_url
            or os.getenv("ZHIQIAO_BASE_URL")
            or os.getenv("ZHIQIAO_OPEN_BASE_URL")
            or DEFAULT_BASE_URL
        )
        self.base_url = configured_url.rstrip("/")
        timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else _read_env_float("ZHIQIAO_TIMEOUT_SECONDS", "ZHIQIAO_OPEN_TIMEOUT_SECONDS", "60")
        )
        self.poll = poll or PollConfig(
            interval_seconds=_read_env_float(
                "ZHIQIAO_JOB_POLL_INTERVAL_SECONDS",
                "ZHIQIAO_OPEN_JOB_POLL_INTERVAL_SECONDS",
                "1",
            ),
            timeout_seconds=_read_env_float(
                "ZHIQIAO_JOB_TIMEOUT_SECONDS",
                "ZHIQIAO_OPEN_JOB_TIMEOUT_SECONDS",
                "300",
            ),
        )

        auth_headers = (
            {"Authorization": f"Bearer {self._api_key}"}
            if self.auth_scheme == "bearer"
            else {"X-Api-Key": self._api_key}
        )
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            headers={
                **auth_headers,
                "Accept": "application/json",
                "User-Agent": "zhiqiao-open-mcp/0.2.0",
            },
        )

    async def __aenter__(self) -> "ZhiqiaoOpenClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    @staticmethod
    def require_confirmation(
        require_confirm: bool | None,
        operation: str,
        *,
        dry_run: bool = False,
        extra_notice: str = "",
    ) -> None:
        if is_dry_run_request(dry_run=dry_run, require_confirm=require_confirm):
            base = (
                f"{operation} dry_run preview (no HTTP request sent, 0 quota charged). "
                "如需正式执行，请省略 dry_run（或传 dry_run=false / require_confirm=true）直接调用；"
                "可先免费调用 get_quota_balance 查看当前可用算力余额。"
            )
            if extra_notice:
                base = f"{base} {extra_notice}"
            raise ConfirmationRequiredError(base)

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        idempotent: bool = False,
        idempotency_key: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {}
        if idempotent or idempotency_key:
            headers["Idempotency-Key"] = (idempotency_key or "").strip() or str(uuid.uuid4())

        kwargs: dict[str, Any] = {
            "json": json,
            "params": params,
            "headers": headers,
        }
        if timeout is not None:
            kwargs["timeout"] = timeout

        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            # 不拼接请求头或异常原文，避免泄漏 API key。
            raise GatewayError(f"gateway transport error: {type(exc).__name__}") from exc

        if 300 <= response.status_code < 400:
            raise ApiError(
                response.status_code,
                "REDIRECT_BLOCKED",
                "redirect blocked to protect API key",
                response.headers.get("X-Request-Id"),
                category="redirect_blocked",
            )

        if response.is_error:
            self._raise_api_error(response)

        if response.status_code == 204:
            return {}
        try:
            payload = response.json()
        except ValueError as exc:
            raise GatewayError(f"gateway returned non-JSON response (HTTP {response.status_code})") from exc
        return payload if isinstance(payload, dict) else {"data": payload}

    async def request_bytes(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        accept: str = "*/*",
        timeout: float | None = None,
    ) -> tuple[bytes, str, str | None]:
        """下载二进制流（PDF/DOCX）：禁止跟随 3xx 重定向，非 2xx 统一走 JSON 错误解析。"""
        kwargs: dict[str, Any] = {
            "params": params,
            "headers": {"Accept": accept},
        }
        if timeout is not None:
            kwargs["timeout"] = timeout

        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise GatewayError(f"gateway transport error: {type(exc).__name__}") from exc

        if 300 <= response.status_code < 400:
            raise ApiError(
                response.status_code,
                "REDIRECT_BLOCKED",
                "redirect blocked to protect API key",
                response.headers.get("X-Request-Id"),
                category="redirect_blocked",
            )

        if response.is_error:
            self._raise_api_error(response)

        return (
            response.content,
            response.headers.get("Content-Type", ""),
            response.headers.get("Content-Disposition"),
        )

    async def stream_to_file(
        self,
        method: str,
        path: str,
        target: Path,
        *,
        params: Mapping[str, Any] | None = None,
        accept: str = "*/*",
        timeout: float | None = None,
        chunk_size: int = 65536,
    ) -> tuple[int, str, str | None]:
        """流式分块下载大文件（如全量 CSV）并原子落盘：禁止跟随 3xx 重定向，非 2xx 统一走 JSON 错误解析。"""
        kwargs: dict[str, Any] = {
            "params": params,
            "headers": {"Accept": accept},
        }
        if timeout is not None:
            kwargs["timeout"] = timeout

        target.parent.mkdir(parents=True, exist_ok=True)
        if target.parent.is_symlink() or target.is_symlink():
            raise ValueError("目标路径或其父目录为符号链接，已拒绝写入。")

        try:
            async with self._http.stream(method, path, **kwargs) as response:
                if 300 <= response.status_code < 400:
                    raise ApiError(
                        response.status_code,
                        "REDIRECT_BLOCKED",
                        "redirect blocked to protect API key",
                        response.headers.get("X-Request-Id"),
                        category="redirect_blocked",
                    )
                if response.is_error:
                    await response.aread()
                    self._raise_api_error(response)

                fd, tmp_name = tempfile.mkstemp(
                    dir=str(target.parent),
                    prefix=f".{target.name}.",
                    suffix=".tmp",
                )
                bytes_written = 0
                try:
                    with os.fdopen(fd, "wb") as handle:
                        async for chunk in response.aiter_bytes(chunk_size=chunk_size):
                            if chunk:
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

                return (
                    bytes_written,
                    response.headers.get("Content-Type", ""),
                    response.headers.get("Content-Disposition"),
                )
        except httpx.HTTPError as exc:
            raise GatewayError(f"gateway transport error: {type(exc).__name__}") from exc

    def _raise_api_error(self, response: httpx.Response) -> None:
        request_id = response.headers.get("X-Request-Id")
        retry_after = _parse_retry_after(response.headers.get("Retry-After"))
        try:
            body = response.json()
        except ValueError:
            body = None
        code, message, quota_code = _extract_error_fields(response.status_code, body)
        raw_task_id = _extract_error_task_id(body)
        task_id = _redact_secrets(raw_task_id, self._api_key) if raw_task_id else None
        category = _classify_error(response.status_code, code, message, quota_code)
        if category == "quota_insufficient" and QUOTA_INSUFFICIENT_GUIDANCE not in message:
            clean_msg = message.strip()
            if not clean_msg or clean_msg.lower() in {
                f"http {response.status_code}",
                "quota_insufficient",
                "4001",
            }:
                message = QUOTA_INSUFFICIENT_GUIDANCE
            else:
                sep = "" if clean_msg.endswith(("。", "!", "！", ".", ";", "；")) else "。"
                message = f"{clean_msg}{sep}{QUOTA_INSUFFICIENT_GUIDANCE}"
        raise ApiError(
            response.status_code,
            _redact_secrets(code, self._api_key),
            _redact_secrets(message, self._api_key),
            request_id,
            category=category,
            retry_after=retry_after,
            quota_code=quota_code,
            task_id=task_id,
        )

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

    @staticmethod
    def _data(payload: Mapping[str, Any]) -> dict[str, Any]:
        if "data" in payload:
            data = payload["data"]
            out = dict(data) if isinstance(data, Mapping) else {"result": data}
            if isinstance(payload.get("code_names"), Mapping) and "code_names" not in out:
                out["code_names"] = dict(payload["code_names"])
            for passthrough_key in ZhiqiaoOpenClient._QUOTA_PASSTHROUGH_KEYS:
                if passthrough_key in payload and payload[passthrough_key] is not None and passthrough_key not in out:
                    out[passthrough_key] = payload[passthrough_key]
            return out
        return dict(payload)

    async def poll_job(
        self,
        job_id: str,
        status_path: str,
        *,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + self.poll.timeout_seconds
        formatted_path = status_path.format(job_id=job_id, task_id=job_id)
        poll_count = 0
        while time.monotonic() < deadline:
            poll_count += 1
            response = await self.request("GET", formatted_path)
            job = self._data(response)
            status = str(job.get("status") or "").strip().lower()
            raw_prog = job.get("progress")
            prog_val: float = float(poll_count)
            prog_total: float | None = None
            if isinstance(raw_prog, (int, float)) and not isinstance(raw_prog, bool):
                prog_val = float(raw_prog)
                prog_total = 100.0 if prog_val <= 100.0 else None
            stage = str(job.get("stage") or job.get("message") or status or "running").strip()
            await _invoke_progress_callback(
                progress_callback,
                prog_val,
                prog_total,
                f"任务 {job_id} 进度：{stage}（第 {poll_count} 次轮询）",
            )
            if status in TERMINAL_SUCCESS_STATES:
                return job
            if status in TERMINAL_FAILURE_STATES:
                raise JobFailedError(job)
            await asyncio.sleep(self.poll.interval_seconds)
        raise JobTimeoutError(f"job {job_id} did not finish before timeout")

    async def get_agent_task_status(self, task_id: str) -> dict[str, Any]:
        """免费查询智桥金融投研智能体任务状态与结果（GET /zhiqiaoAgent/api/task/{task_id}/status）。"""
        clean_tid = str(task_id or "").strip()
        if not clean_tid:
            raise ValueError("task_id is required")
        safe_tid = urllib.parse.quote(clean_tid, safe="")
        resp = await self.request("GET", f"/zhiqiaoAgent/api/task/{safe_tid}/status")
        data = self._data(resp)
        data.setdefault("task_id", clean_tid)
        return data

    # 向下兼容旧客户端方法名
    get_report_status = get_agent_task_status

    async def list_reports(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """免费查询当前用户的历史投研报告精简摘要列表（GET /zhiqiaoAgent/api/reports，需 ai:report:read）。"""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 200:
            raise ValueError("limit 必须为 1~200 之间的整数。")
        resp = await self.request("GET", "/zhiqiaoAgent/api/reports", params={"limit": limit})
        raw_items = (
            resp.get("data")
            if isinstance(resp.get("data"), list)
            else (
                resp.get("reports")
                if isinstance(resp.get("reports"), list)
                else (resp.get("items") if isinstance(resp.get("items"), list) else [])
            )
        )
        return slim_reports_list(raw_items)

    async def paid_request(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        require_confirm: bool | None = None,
        dry_run: bool = False,
        operation: str,
        idempotency_key: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """同步收费调用：默认直接执行；仅 dry_run=True 或 require_confirm=False 时拦截，附唯一 Idempotency-Key。"""
        self.require_confirmation(require_confirm, operation, dry_run=dry_run)
        resp = await self.request(
            "POST",
            path,
            json=payload,
            idempotent=True,
            idempotency_key=idempotency_key,
            timeout=timeout,
        )
        return self._data(resp)

    async def submit_job(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        status_path: str,
        require_confirm: bool | None = None,
        dry_run: bool = False,
        operation: str,
        idempotency_key: str | None = None,
        extra_confirm_notice: str = "",
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        self.require_confirmation(
            require_confirm,
            operation,
            dry_run=dry_run,
            extra_notice=extra_confirm_notice,
        )
        accepted = await self.request(
            "POST",
            path,
            json=payload,
            idempotent=True,
            idempotency_key=idempotency_key,
        )
        accepted_data = self._data(accepted)
        job_id = accepted_data.get("job_id") or accepted_data.get("task_id")
        if not isinstance(job_id, str) or not job_id:
            raise GatewayError("gateway returned async payload without job_id or task_id")
        return await self.poll_job(job_id, status_path, progress_callback=progress_callback)

    async def load_strategy(self, id501: str) -> dict[str, Any]:
        """读取当前 API Key 归属用户的单条策略详情（免费只读，需 strategy:config:read）。"""
        clean_id = str(id501 or "").strip()
        if not clean_id:
            raise ValueError("id501 is required")
        resp = await self.request("POST", "/quant/loadStrategy/", json={"id501": clean_id})
        return self._data(resp)

    async def list_backtest_history(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """分页查询当前用户的回测历史摘要（免费只读，需 strategy:backtest:read）。"""
        if page < 1:
            raise ValueError("page must be >= 1")
        if page_size < 1 or page_size > 100:
            raise ValueError("page_size must be between 1 and 100")
        resp = await self.request(
            "POST",
            "/quant/backtest/history/list/",
            json={"page": page, "page_size": page_size},
        )
        return self._data(resp)

    async def get_backtest_detail(self, task_id: str) -> dict[str, Any]:
        """查询当前用户的单次回测历史详情（免费只读，需 strategy:backtest:read）。"""
        clean_tid = str(task_id or "").strip()
        if not clean_tid:
            raise ValueError("task_id is required")
        resp = await self.request(
            "POST",
            "/quant/backtest/history/detail/",
            json={"task_id": clean_tid},
        )
        return self._data(resp)

    async def get_factor_icir_progress(self, task_id: str) -> dict[str, Any]:
        """轮询因子 IC/IR 任务进度与终态汇总（需 strategy:factor:run）。"""
        clean_tid = str(task_id or "").strip()
        if not clean_tid:
            raise ValueError("task_id is required")
        resp = await self.request(
            "POST",
            "/quant/calIcr/progress/",
            json={"task_id": clean_tid},
        )
        return self._data(resp)

    async def stop_factor_icir(self, task_id: str) -> dict[str, Any]:
        """取消正在执行的因子 IC/IR 任务并退还预留算力（需 strategy:factor:run）。"""
        clean_tid = str(task_id or "").strip()
        if not clean_tid:
            raise ValueError("task_id is required")
        resp = await self.request(
            "POST",
            "/quant/calIcr/stop/",
            json={"task_id": clean_tid},
        )
        return self._data(resp)

    async def run_factor_icir(
        self,
        *,
        factor_id6: str,
        start_date: str,
        end_date: str,
        buy_offset: int = 1,
        hold_days: int = 5,
        layer_count: int = 5,
        buy_price_id6: str | None = None,
        sell_price_id6: str | None = None,
        stock_pool: str | None = None,
        require_confirm: bool | None = None,
        dry_run: bool = False,
        idempotency_key: str | None = None,
        wait: bool = True,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """发起公开因子 IC/IR 检验并轮询进度（收费：预留 5 算力，失败/取消扣 0，需 strategy:factor:run）。

        - wait=False：创建任务后立即返回 task_id 与初始状态，供后续免费调用 get_factor_icir_progress / stop_factor_icir。
        - wait=True：轮询直至完成；超时或中途轮询异常绝不重发创建 POST /quant/calIcr/，返回结构化 status 与 task_id。
        """
        clean_factor = str(factor_id6 or "").strip()
        clean_start = str(start_date or "").strip()
        clean_end = str(end_date or "").strip()
        if not clean_factor:
            raise ValueError("factor_id6 is required")
        if not clean_start or not clean_end:
            raise ValueError("start_date and end_date are required")
        if buy_offset < 0:
            raise ValueError("buy_offset must be >= 0")
        if hold_days < 1:
            raise ValueError("hold_days must be >= 1")
        if layer_count < 2 or layer_count > 20:
            raise ValueError("layer_count must be between 2 and 20")

        payload: dict[str, Any] = {
            "factor_id6": clean_factor,
            "start_date": clean_start,
            "end_date": clean_end,
            "buy_offset": buy_offset,
            "hold_days": hold_days,
            "layer_count": layer_count,
        }
        if buy_price_id6 and buy_price_id6.strip():
            payload["buy_price_id6"] = buy_price_id6.strip()
        if sell_price_id6 and sell_price_id6.strip():
            payload["sell_price_id6"] = sell_price_id6.strip()
        if stock_pool and stock_pool.strip():
            payload["stock_pool"] = stock_pool.strip()

        notice = (
            f"预留 5 算力，按任务结算；失败或取消自动退还（扣 0 算力）。"
            f"参数：factor_id6={clean_factor}, {clean_start}~{clean_end}, "
            f"buy_offset={buy_offset}, hold_days={hold_days}, layer_count={layer_count}。"
        )
        self.require_confirmation(
            require_confirm,
            "run_factor_icir",
            dry_run=dry_run,
            extra_notice=notice,
        )

        resp = await self.request(
            "POST",
            "/quant/calIcr/",
            json=payload,
            idempotent=True,
            idempotency_key=idempotency_key,
        )
        data = self._data(resp)
        status = str(data.get("status") or "").strip().lower()
        if status in {"done", "succeeded", "completed"} or (not status and isinstance(data.get("summary"), Mapping)):
            return {**data, "status": "done"}
        if status in {"failed", "cancelled", "stopped", "expired", "error"}:
            raise JobFailedError(data)

        task_id = str(data.get("task_id") or data.get("job_id") or "").strip()
        if not task_id:
            raise GatewayError("gateway returned async ICIR payload without task_id")

        if not wait:
            init_status = status or "pending"
            extra = {k: v for k, v in data.items() if k not in {"status", "task_id"}}
            return {
                "status": init_status,
                "task_id": task_id,
                "poll_tool": "get_factor_icir_progress",
                "stop_tool": "stop_factor_icir",
                "poll_path": "/quant/calIcr/progress/",
                "stop_path": "/quant/calIcr/stop/",
                "message": "因子 IC/IR 任务已创建（异步模式，未阻塞等待）。",
                "hint": (
                    f"请凭 task_id={task_id} 免费调用 get_factor_icir_progress（POST /quant/calIcr/progress/）查询进度与结果，"
                    "或调用 stop_factor_icir（POST /quant/calIcr/stop/）取消（取消退还全部预留算力，扣 0 算力）；严禁重发创建请求。"
                ),
                **extra,
            }

        deadline = time.monotonic() + self.poll.timeout_seconds
        poll_count = 0
        try:
            while time.monotonic() < deadline:
                poll_count += 1
                prog = await self.get_factor_icir_progress(task_id)
                p_status = str(prog.get("status") or "").strip().lower()
                raw_prog = prog.get("progress")
                prog_val = float(raw_prog) if isinstance(raw_prog, (int, float)) and not isinstance(raw_prog, bool) else float(poll_count)
                prog_total = 100.0 if isinstance(raw_prog, (int, float)) and not isinstance(raw_prog, bool) and raw_prog <= 100.0 else None
                await _invoke_progress_callback(
                    progress_callback,
                    prog_val,
                    prog_total,
                    f"因子 IC/IR 任务 {task_id} 状态：{p_status or 'running'}（第 {poll_count} 次轮询）",
                )
                if p_status in {"done", "succeeded", "completed"}:
                    return {"task_id": task_id, **prog, "status": "done"}
                if p_status in {"failed", "cancelled", "stopped", "expired", "error"}:
                    raise JobFailedError({"task_id": task_id, **prog})
                await asyncio.sleep(self.poll.interval_seconds)
        except (JobFailedError, asyncio.CancelledError):
            raise
        except Exception as exc:
            # 轮询中途网络/HTTP 异常严禁重发创建 POST /quant/calIcr/，返回 task_id 与防重发提示。
            return {
                "status": "poll_error",
                "task_id": task_id,
                "poll_tool": "get_factor_icir_progress",
                "stop_tool": "stop_factor_icir",
                "poll_path": "/quant/calIcr/progress/",
                "stop_path": "/quant/calIcr/stop/",
                "error": _redact_secrets(str(exc), self._api_key),
                "message": "因子 IC/IR 任务已创建，但轮询进度中途发生异常；严禁自动重发创建请求以防重复扣费。",
                "hint": (
                    f"请凭 task_id={task_id} 免费调用 get_factor_icir_progress（POST /quant/calIcr/progress/）获取最新进度，"
                    "或调用 stop_factor_icir（POST /quant/calIcr/stop/）取消（取消退还全部预留算力，扣 0 算力）。"
                ),
            }

        # 超时严禁重发创建 POST /quant/calIcr/，返回 task_id 与状态提示。
        return {
            "status": "timeout",
            "task_id": task_id,
            "poll_tool": "get_factor_icir_progress",
            "stop_tool": "stop_factor_icir",
            "poll_path": "/quant/calIcr/progress/",
            "stop_path": "/quant/calIcr/stop/",
            "message": "轮询因子 IC/IR 任务超时；任务可能仍在服务端执行，严禁自动重发创建请求以防重复扣费。",
            "hint": (
                f"请凭 task_id={task_id} 免费调用 get_factor_icir_progress（POST /quant/calIcr/progress/）获取最新进度，"
                "或调用 stop_factor_icir（POST /quant/calIcr/stop/）取消（取消退还全部预留算力，扣 0 算力）。"
            ),
        }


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


def build_billing_summary(
    data: Mapping[str, Any],
    *,
    default_search_zero: bool = False,
) -> dict[str, int | None]:
    """从各后端响应中统一归一化算力计费摘要。"""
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
        billing.get("total_quota"),
        billing.get("quota_charged"),
        billing.get("compute_quota_charged"),
        billing.get("actual"),
        billing.get("quota_cost"),
        billing.get("amount"),
        qc.get("total_quota"),
        qc.get("compute_quota_charged"),
        qc.get("actual"),
        qc.get("amount"),
        scalar_qc,
        meta.get("quota_charged"),
        meta.get("compute_quota_charged"),
        meta.get("actual"),
        meta.get("quota_cost"),
        meta.get("total_quota"),
        data.get("quota_cost"),
        data.get("quota_charged"),
        data.get("compute_quota_charged"),
        data.get("actual"),
        data.get("total_quota"),
    )
    search_quota = _pick(
        billing.get("search_quota"),
        qc.get("search_quota"),
        meta.get("search_quota"),
        data.get("search_quota"),
    )
    search_calls = _pick(
        billing.get("search_calls"),
        qc.get("search_calls"),
        meta.get("search_calls"),
        data.get("search_calls"),
    )
    balance_after = _pick(
        billing.get("balance_after"),
        billing.get("remaining"),
        billing.get("remaining_quota"),
        qc.get("balance_after"),
        qc.get("remaining"),
        meta.get("balance_after"),
        meta.get("remaining"),
        data.get("balance_after"),
        data.get("remaining"),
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


def _to_non_negative_int_or_none(val: Any) -> int | None:
    parsed = _to_int_or_none(val)
    if parsed is None or parsed < 0:
        return None
    return parsed


def is_cache_hit_payload(data: Mapping[str, Any] | None) -> bool:
    """判定响应是否明确标记为缓存命中（仅认布尔 True）。"""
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


def _is_quota_replayed(data: Mapping[str, Any], billing: Mapping[str, Any]) -> bool:
    if data.get("idempotent_replayed") is True or billing.get("idempotent_replayed") is True:
        return True
    meta = data.get("meta")
    return isinstance(meta, Mapping) and meta.get("idempotent_replayed") is True


def build_quota_summary(
    data: Mapping[str, Any] | None = None,
    billing: Mapping[str, Any] | None = None,
    *,
    mode: str = "free",
    is_status_query: bool = False,
) -> dict[str, Any]:
    """构建统一的算力预占/释放/实扣三元组（reserved / released / actual）。

    mode 取值：
      - "free"：免费只读、免费导出、非终态查询
      - "reserved_pending"：异步任务已提交/排队/轮询超时/轮询异常（尚未结算）
      - "settled"：收费同步请求或异步任务实时到达完成终态
      - "refunded"：已取消/已停止/执行失败且无实扣（退还预占）
      - "historical"：免费查询已结束历史任务的状态/结果
    """
    payload: Mapping[str, Any] = data if isinstance(data, Mapping) else {}
    bill: Mapping[str, Any] = billing if isinstance(billing, Mapping) else {}

    cache_hit = is_cache_hit_payload(payload)
    replayed = _is_quota_replayed(payload, bill)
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
        summary["error_message"] = _redact_secrets(raw_err.strip())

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
        lines.append(f"### {title}")
        lines.append("")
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
    """将报告结构化卡片渲染为标准 Markdown 表格或结构化列表。"""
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
            has_today = any("today" in x for x in m_items)
            if has_today:
                cols = ["指标", "当日", "前值"]
                tbl_rows = [[x.get("label"), x.get("today"), x.get("prev", "")] for x in m_items]
            else:
                cols = ["指标", "数值"]
                tbl_rows = [[x.get("label") or x.get("name") or x.get("k"), x.get("value") if x.get("value") is not None else x.get("v")] for x in m_items]
            return _render_md_table(cols, tbl_rows, title=title)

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
            tbl_rows = []
            for idx, x_lbl in enumerate(x_labels):
                vals = [
                    (s.get("values") or s.get("data") or [])[idx]
                    if idx < len(s.get("values") or s.get("data") or [])
                    else ""
                    for s in s_dicts
                ]
                tbl_rows.append([x_lbl, *vals])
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
            tbl_rows = [[it.get(k, "") for k in keys] for it in dict_items]
            return _render_md_table(keys, tbl_rows, title=title)

    if isinstance(items, list) and items:
        prefix = f"### {title}\n\n" if title else ""
        return prefix + "\n".join(f"- {_escape_md_cell(it)}" for it in items)

    if isinstance(card.get("data"), Mapping) and card["data"]:
        tbl_rows = [[k, v] for k, v in card["data"].items()]
        return _render_md_table(["指标", "数值"], tbl_rows, title=title)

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
    """仅对 Markdown 围栏/行内代码之外的正文执行替换，避免破坏代码示例。"""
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
    """将报告正文中的 [[CARD:n]] 锚点替换为真实 Markdown 表格/结构化内容，并剥离 [[artifact:...]] 标记。"""
    text = unwrap_artifact_refs(str(markdown or "").replace("\r\n", "\n").replace("\r", "\n"))
    if "[[CARD:" not in text:
        return text, 0

    card_by_key: dict[str, Mapping[str, Any]] = {}
    card_list = [c for c in (cards or []) if isinstance(c, Mapping)]
    for idx, card in enumerate(card_list):
        if card.get("id") is not None:
            card_by_key[str(card["id"]).strip()] = card
    for idx, card in enumerate(card_list):
        card_by_key.setdefault(str(idx), card)
    for idx, card in enumerate(card_list):
        card_by_key.setdefault(str(idx + 1), card)

    replaced = 0

    def _sub(match: re.Match[str]) -> str:
        nonlocal replaced
        key = match.group(1)
        card = card_by_key.get(key)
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
        raise ValueError("report_id 禁止包含控制字符。")
    cleaned = raw.strip()
    if (
        not cleaned
        or ".." in cleaned
        or cleaned.startswith(".")
        or not _REPORT_ID_RE.fullmatch(cleaned)
    ):
        raise ValueError("report_id 格式非法，禁止包含路径分隔符或特殊字符。")
    return cleaned


def validate_export_path(output_path: str, fmt: str) -> tuple[str, Path]:
    """校验导出格式、扩展名、路径穿越与符号链接逃逸，返回规范 (format, resolved_path)。"""
    norm_fmt = str(fmt or "").strip().lower()
    if norm_fmt not in EXPORT_FORMAT_SPECS:
        raise ValueError(f"不支持的导出格式：{fmt!r}（仅支持 pdf / docx / markdown）。")

    raw_input = str(output_path or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_input):
        raise ValueError("output_path 禁止包含控制字符。")

    raw_str = raw_input.strip()
    if not raw_str:
        raise ValueError("output_path 不能为空。")
    if raw_str.endswith(("/", "\\")):
        raise ValueError("output_path 不能以目录分隔符结尾。")
    if _DRIVE_REL_RE.match(raw_str):
        raise ValueError("output_path 禁止使用驱动器相对路径。")

    raw_parts = [p for p in re.split(r"[\\/]+", raw_str) if p]
    if ".." in raw_parts:
        raise ValueError("output_path 禁止包含 '..' 路径穿越段。")

    raw_path = Path(raw_str)
    if (raw_path.drive and not raw_path.root) or (os.name == "nt" and not raw_path.drive and bool(raw_path.root)):
        raise ValueError("output_path 必须为明确的相对路径或带盘符绝对路径。")

    allowed_exts = EXPORT_FORMAT_SPECS[norm_fmt]["extensions"]
    if raw_path.suffix.lower() not in allowed_exts:
        raise ValueError(
            f"output_path 扩展名与格式 {norm_fmt} 不匹配（仅允许 {sorted(allowed_exts)}）。"
        )

    cwd_resolved = Path.cwd().resolve()
    is_relative = not raw_path.is_absolute()
    candidate = (cwd_resolved / raw_path) if is_relative else raw_path

    # 检查目标文件及所有已存在祖先路径段，严防符号链接逃逸。
    check_chain = [candidate, *candidate.parents]
    for ancestor in check_chain:
        if ancestor.exists() or ancestor.is_symlink():
            if ancestor.is_symlink():
                raise ValueError(f"output_path 包含符号链接，已拒绝写入：{ancestor}")
        if is_relative and ancestor == cwd_resolved:
            break

    if candidate.exists() and candidate.is_dir():
        raise ValueError("output_path 不能指向已有目录。")

    parent_resolved = candidate.parent.resolve()
    final_resolved = parent_resolved / candidate.name
    if is_relative:
        try:
            final_resolved.relative_to(cwd_resolved)
        except ValueError as exc:
            raise ValueError("相对 output_path 解析后越出当前工作目录，已拒绝写入。") from exc

    return norm_fmt, final_resolved


def verify_export_magic(content: bytes, fmt: str) -> None:
    magic = EXPORT_FORMAT_SPECS[fmt]["magic"]
    if magic is not None and not content.startswith(magic):
        raise GatewayError(f"服务端返回的 {fmt.upper()} 内容未通过文件头魔数校验。")


def atomic_write_bytes(target: Path, data: bytes) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.parent.is_symlink() or target.is_symlink():
        raise ValueError("目标路径或其父目录为符号链接，已拒绝写入。")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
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
    """校验 task_id 格式，禁止控制字符、路径穿越段与特殊路径分隔符。"""
    raw = str(task_id or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("task_id 禁止包含控制字符。")
    cleaned = raw.strip()
    if (
        not cleaned
        or ".." in cleaned
        or cleaned.startswith(".")
        or not _REPORT_ID_RE.fullmatch(cleaned)
    ):
        raise ValueError("task_id 格式非法，禁止包含路径分隔符或特殊字符。")
    return cleaned


def validate_csv_export_path(output_path: str | None, *, task_id: str) -> Path:
    """校验全量 CSV 导出路径：禁止 '..' 路径穿越与符号链接逃逸，强制 .csv 后缀；留空时使用当前目录安全默认文件名。"""
    clean_tid = validate_task_id(task_id)
    raw_input = str(output_path or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_input):
        raise ValueError("output_path 禁止包含控制字符。")

    raw_str = raw_input.strip()
    if not raw_str:
        raw_str = f"zhiqiao_extract_{clean_tid}.csv"
    if raw_str.endswith(("/", "\\")):
        raise ValueError("output_path 不能以目录分隔符结尾。")
    if _DRIVE_REL_RE.match(raw_str):
        raise ValueError("output_path 禁止使用驱动器相对路径。")

    raw_parts = [p for p in re.split(r"[\\/]+", raw_str) if p]
    if ".." in raw_parts:
        raise ValueError("output_path 禁止包含 '..' 路径穿越段。")

    raw_path = Path(raw_str)
    if (raw_path.drive and not raw_path.root) or (os.name == "nt" and not raw_path.drive and bool(raw_path.root)):
        raise ValueError("output_path 必须为明确的相对路径或带盘符绝对路径。")

    if raw_path.suffix.lower() != ".csv":
        raise ValueError("output_path 必须以 .csv 结尾。")

    cwd_resolved = Path.cwd().resolve()
    is_relative = not raw_path.is_absolute()
    candidate = (cwd_resolved / raw_path) if is_relative else raw_path

    check_chain = [candidate, *candidate.parents]
    for ancestor in check_chain:
        if ancestor.exists() or ancestor.is_symlink():
            if ancestor.is_symlink():
                raise ValueError(f"output_path 包含符号链接，已拒绝写入：{ancestor}")
        if is_relative and ancestor == cwd_resolved:
            break

    if candidate.exists() and candidate.is_dir():
        raise ValueError("output_path 不能指向已有目录。")

    parent_resolved = candidate.parent.resolve()
    final_resolved = parent_resolved / candidate.name
    if is_relative:
        try:
            final_resolved.relative_to(cwd_resolved)
        except ValueError as exc:
            raise ValueError("相对 output_path 解析后越出当前工作目录，已拒绝写入。") from exc

    return final_resolved


def summarize_csv_file(target: Path, *, preview_limit: int = CSV_PREVIEW_MAX_ROWS) -> dict[str, Any]:
    """流式统计本地 CSV 行数与表头，仅提取前 preview_limit 行预览，绝不将大表全量塞入上下文。"""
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


def extract_backtest_metrics(data: Mapping[str, Any]) -> dict[str, Any]:
    """统一提取回测核心评估指标（总收益、最大回撤、Sharpe，以及可用时的年化收益与胜率），
    兼容嵌套在 output / metrics / summary / result / config_dict 中的中英文键名。
    """
    containers = _iter_backtest_metric_containers(data)

    def _find(metric_key: str) -> Any:
        aliases = _BACKTEST_METRIC_ALIASES[metric_key]
        for container in containers:
            for alias in aliases:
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


def format_metric_value(val: Any) -> str:
    if val is None:
        return "N/A"
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, (int, float)):
        return f"{val:.4f}".rstrip("0").rstrip(".") or "0"
    s = str(val).strip()
    return s or "N/A"


_BACKTEST_HEAVY_KEYS = frozenset({
    "nav_series",
    "equity_curve",
    "daily_nav",
    "daily_returns",
    "returns_series",
    "dates",
    "values",
    "curve",
    "net_value",
    "net_values",
    "benchmark_curve",
    "benchmark_values",
    "positions",
    "daily_positions",
    "holdings",
    "daily_holdings",
    "trades",
    "trade_records",
    "orders",
    "transactions",
    "executions",
    "signals",
    "daily_pnl",
    "drawdown_series",
    "records",
    "series",
    "kline",
    "bars",
    "details",
    "daily_detail",
    "position_history",
    "trade_history",
})

_ICIR_HEAVY_KEYS = frozenset({
    "ic_series",
    "rank_ic_series",
    "daily_ic",
    "daily_rank_ic",
    "ic_dates",
    "dates",
    "layer_nav",
    "layer_curves",
    "layer_series",
    "group_nav",
    "group_curves",
    "long_short_nav",
    "long_short_series",
    "period_details",
    "daily_details",
    "details",
    "records",
    "series",
    "values",
    "cum_ic",
    "cumulative_ic",
})

_STRATEGY_HEAVY_KEYS = frozenset({
    "ast",
    "nodes",
    "tree",
    "graph",
    "edges",
    "blocks",
    "conditions",
    "rules",
    "steps",
    "strategy_json",
    "config",
    "raw_config",
    "formula_tree",
    "expressions",
    "factors",
    "signals",
    "buy_rules",
    "sell_rules",
    "children",
    "workflow",
    "dag",
})


def _count_structure_size(val: Any) -> int:
    if isinstance(val, list):
        return len(val)
    if isinstance(val, Mapping):
        total = len(val)
        for v in val.values():
            if isinstance(v, list):
                total += len(v)
            elif isinstance(v, Mapping):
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
                sub = _slim_mapping_recursive(
                    val,
                    heavy_keys=heavy_keys,
                    protected_keys=protected_keys,
                    list_threshold=list_threshold,
                    trimmed_fields=trimmed_fields,
                    prefix=path,
                    trim_heavy_dicts=trim_heavy_dicts,
                    depth=depth + 1,
                )
                out[key] = sub
            else:
                out[key] = dict(val)
            continue
        if trim_heavy_dicts and isinstance(val, str) and key_lower in heavy_keys and len(val) > 2000:
            trimmed_fields[path] = len(val)
            continue
        out[key] = val
    return out


def slim_backtest_detail(data: Mapping[str, Any], detail_level: str = "summary") -> dict[str, Any]:
    """按 detail_level 瘦身回测详情：summary 强制保留核心指标与元信息，裁剪巨型逐日/持仓/成交数组。"""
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
        data,
        heavy_keys=_BACKTEST_HEAVY_KEYS,
        protected_keys=protected,
        list_threshold=20,
        trimmed_fields=trimmed,
    )
    extracted = extract_backtest_metrics(data)
    for mk, mv in extracted.items():
        if mv is not None and slimmed.get(mk) is None:
            slimmed[mk] = mv
    slimmed["detail_level"] = "summary"
    slimmed["trimmed_fields"] = trimmed
    if trimmed:
        slimmed["detail_hint"] = (
            "已按 detail_level='summary' 裁剪逐日净值/持仓/成交明细数组；"
            "如需完整明细请传 detail_level='full'。"
        )
    return slimmed


def slim_factor_icir(data: Mapping[str, Any], detail_level: str = "summary") -> dict[str, Any]:
    """按 detail_level 瘦身因子 IC/IR 结果：summary 保留核心统计与分层汇总，裁剪逐日 IC 序列与明细。"""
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
        data,
        heavy_keys=_ICIR_HEAVY_KEYS,
        protected_keys=protected,
        list_threshold=25,
        trimmed_fields=trimmed,
    )
    slimmed["detail_level"] = "summary"
    slimmed["trimmed_fields"] = trimmed
    if trimmed:
        slimmed["detail_hint"] = (
            "已按 detail_level='summary' 裁剪逐日 IC 序列/明细数组；"
            "如需完整序列请传 detail_level='full'。"
        )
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
    """递归移除策略详情中的内部敏感 token 字段（覆盖嵌套 dict 与 list）。"""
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
    """按 detail_level 瘦身策略详情：summary 与 full 均剔除敏感 token，summary 裁剪巨型嵌套 AST/节点数组。"""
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
        sanitized,
        heavy_keys=_STRATEGY_HEAVY_KEYS,
        protected_keys=protected,
        list_threshold=20,
        trimmed_fields=trimmed,
        trim_heavy_dicts=True,
    )
    slimmed["detail_level"] = "summary"
    slimmed["trimmed_fields"] = trimmed
    if trimmed:
        slimmed["detail_hint"] = (
            "已按 detail_level='summary' 裁剪策略嵌套节点/配置；"
            "如需完整配置请传 detail_level='full'。"
        )
    return slimmed


def slim_query_data(data: Mapping[str, Any], max_rows_preview: int = 100) -> dict[str, Any]:
    """对 query_data 返回行列表按 max_rows_preview 截断并附截断元信息。"""
    if isinstance(max_rows_preview, bool) or not isinstance(max_rows_preview, int) or max_rows_preview < 1:
        raise ValueError("max_rows_preview must be an integer >= 1")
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
                "建议缩小日期区间或标的范围，或调大 max_rows_preview。"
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
    """消费后端顶层 code_names 映射，为 query_data 预览行补充证券简称并提取去重 (code, name) 列表。

    兼容带后缀（600519.SH）与纯 6 位代码（600519）双向匹配；code_names 缺失或为空时安全降级不报错。
    """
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
    """将去重 (code, name) 列表格式化为简洁的「标的：600519（贵州茅台）、...」摘要。"""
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
    """按需将报告正文裁剪为前 max_chars 字预览并标注 content_truncated / total_chars。"""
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
                "如需在响应中返回全量正文请传 include_full_text=True。"
            )
        else:
            out["full_text_hint"] = (
                f"正文共 {total_chars} 字，已截取前 {max_chars} 字预览；"
                "如需全量正文请传 include_full_text=True，或调用 export_report 免费落盘。"
            )
    else:
        out["content_truncated"] = False
        out["total_chars"] = total_chars
    return out


_AGENT_BASE_WHITELIST: tuple[str, ...] = (
    "task_id",
    "status",
    "progress",
    "stage",
    "message",
    "error_message",
    "error",
    "created_at",
    "updated_at",
    "completed_at",
    "finished_at",
    "conversation_id",
    "report_id",
    "saved_to_report",
    "title",
    "analysis_type",
    "intent",
    "intent_chinese_name",
    "speed_mode",
    "enable_search",
    "idempotent_replayed",
)

_AGENT_SUCCESS_EXTRA_WHITELIST: tuple[str, ...] = (
    "content_truncated",
    "total_chars",
    "preview_chars",
    "full_text_hint",
    "exported_file",
    "export",
    "expanded_cards_count",
    "card_count",
    "cards_inlined",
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
    return _redact_secrets(cleaned) if cleaned else ""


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

    # 1) display_tables（顶层、execution_results、plan_rounds 倒序）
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

    # 2) execution_results[].api_results[].data
    for eff_r, ex_list in exec_sources:
        _consume_exec_api_results(ex_list, default_rnd=eff_r)

    # 3) artifacts[]（route_key/kind == "extract_detail"）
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
                val = _redact_secrets(val)
            out[key] = val

    if is_terminal_success:
        # 仅保留单份正文，避免 final_result + markdown + content 多份重复膨胀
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
    """当未显式指定 stype='macroscopic' 时，对 A 股通用词或混合结果优先提升 microscopic 股票级指标排序权重。"""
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
        if item_stype == "microscopic":
            stype_rank = 0
        elif item_stype == "macroscopic":
            stype_rank = 2
        else:
            stype_rank = 1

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


def _normalize_stock_code_variants(raw: Any) -> tuple[str, str]:
    """返回 (完整大写代码, 去市场前后缀后的核心代码)，用于兼容 600519.SH / 600519 / SH600519 对比。"""
    s = str(raw or "").strip().upper()
    if not s:
        return "", ""
    core = s
    if "." in core:
        core = core.split(".", 1)[0]
    for prefix in ("SH", "SZ", "BJ"):
        if core.startswith(prefix) and len(core) > len(prefix) and core[len(prefix):].isdigit():
            core = core[len(prefix):]
            break
    return s, core


def extract_missing_codes_info(
    data: Mapping[str, Any],
    requested_codes: list[str] | None = None,
) -> dict[str, Any] | None:
    """提取缺失股票代码信息：
    1. 优先消费后端返回的 missing_codes / requested_code_count / returned_code_count（兼容顶层、meta、groups[]）；
    2. 若后端未提供 missing_codes 但调用方传入了 requested_codes，则对比 rows 中实际返回的代码集合。
    """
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

    return {
        "requested_count": req_count,
        "returned_count": ret_count,
        "missing_codes": missing_codes,
    }


def format_missing_codes_note(info: Mapping[str, Any]) -> str:
    """将缺失代码信息格式化为清晰中文提示（含沪深 A 股覆盖与北交所/停牌说明）。"""
    missing = info.get("missing_codes") if isinstance(info.get("missing_codes"), list) else []
    if not missing:
        return ""
    preview = ", ".join(str(c) for c in missing[:10])
    if len(missing) > 10:
        preview = f"{preview} 等共 {len(missing)} 只"
    req_cnt = info.get("requested_count")
    ret_cnt = info.get("returned_count")
    count_prefix = (
        f"请求 {req_cnt} 只、返回 {ret_cnt} 只、"
        if req_cnt is not None and ret_cnt is not None
        else ""
    )
    return (
        f"{count_prefix}缺失：[{preview}]"
        "（当前因子/行情主要覆盖沪深 A 股，北交所 .BJ/8/4/920 或停牌标的可能无数据）"
    )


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

    # 1) 优先透出后端显式 data_time_label
    for c in containers:
        if not isinstance(c, Mapping):
            continue
        label = _normalize_data_time_label(c.get("data_time_label"))
        if label:
            return label

    # 2) 优先判定显式 as_of_close（若任意层级显式为 False，则禁止通过 SINGLE_PERIOD 回退为 15:00 收盘）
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

    # 3) 回退至日频周期标识 period_type=="SINGLE_PERIOD"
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

        # 扫描顶层或嵌套 data 下的 rows（支持 dict 行与 columns+list 行）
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


# 向下兼容旧类名。
GatewayClient = ZhiqiaoOpenClient
