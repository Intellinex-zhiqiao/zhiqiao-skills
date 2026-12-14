"""直连智桥公网 API（https://api.zhiqiaocaijing.com）的异步客户端。"""

from __future__ import annotations

import asyncio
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
    ):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.request_id = request_id
        self.category = category
        self.retry_after = retry_after
        self.quota_code = quota_code
        super().__init__(f"[{status_code} {category}] {code}: {message}")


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
    if status_code == 402 or quota_code == 4001 or lower == "quota_insufficient":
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


def _extract_error_fields(
    status_code: int, body: Any
) -> tuple[str, str, int | None]:
    """解析公网服务的常见错误响应体：
    1. AI 服务（/zhiqiaoAgent）: {"detail": {"code", "message", "quota_code"}}、{"detail": "..."}、{"detail": [...]} 或 {"error": {"code", "message"}}
    2. 量化服务（/quant）: {"statusCode": 4xx/5xx, "data": {"error": "<code>", "message"?: "..."}}
    3. 通用扁平格式: {"code": "...", "message": "..."}
    """
    default_msg = f"HTTP {status_code}"
    if not isinstance(body, Mapping):
        return "HTTP_ERROR", default_msg, None

    quota_code: int | None = None

    # 1) AI 服务 detail（dict / list / str）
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

    # 2) Nested error object (e.g. concurrency 429)
    error = body.get("error")
    if isinstance(error, Mapping):
        code = str(error.get("code") or "HTTP_ERROR")
        message = str(error.get("message") or default_msg)
        return code, message, None
    if isinstance(error, str) and error.strip():
        return error.strip(), str(body.get("message") or error.strip()), None

    # 3) 量化服务标准包壳: {"statusCode": ..., "data": {"error": "..."}}
    data = body.get("data")
    if isinstance(data, Mapping) and data.get("error") is not None:
        data_err = data.get("error")
        if isinstance(data_err, Mapping):
            code = str(data_err.get("code") or "HTTP_ERROR")
            message = str(data_err.get("message") or default_msg)
            return code, message, None
        code = str(data_err).strip() or "HTTP_ERROR"
        message = str(data.get("message") or code)
        return code, message, None

    # 4) Flat top-level code/message
    if "code" in body or "message" in body:
        code = str(body.get("code") or "HTTP_ERROR")
        message = str(body.get("message") or default_msg)
        return code, message, None

    return "HTTP_ERROR", default_msg, None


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
    - 默认鉴权头：`X-Api-Key: sk-...`（可选 `auth_scheme="bearer"` 发送 `Authorization: Bearer sk-...`）。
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
        require_confirm: bool,
        operation: str,
        *,
        extra_notice: str = "",
    ) -> None:
        if require_confirm is not True:
            base = (
                f"{operation} is billable or mutating; set require_confirm=true after user approval. "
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

    def _raise_api_error(self, response: httpx.Response) -> None:
        request_id = response.headers.get("X-Request-Id")
        retry_after = _parse_retry_after(response.headers.get("Retry-After"))
        try:
            body = response.json()
        except ValueError:
            body = None
        code, message, quota_code = _extract_error_fields(response.status_code, body)
        category = _classify_error(response.status_code, code, message, quota_code)
        raise ApiError(
            response.status_code,
            _redact_secrets(code, self._api_key),
            _redact_secrets(message, self._api_key),
            request_id,
            category=category,
            retry_after=retry_after,
            quota_code=quota_code,
        )

    @staticmethod
    def _data(payload: Mapping[str, Any]) -> dict[str, Any]:
        if "data" in payload:
            data = payload["data"]
            return dict(data) if isinstance(data, Mapping) else {"result": data}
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
        require_confirm: bool,
        operation: str,
        idempotency_key: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """同步收费调用：先过确认门，再带唯一 Idempotency-Key 发一次，返回解包后的 data。"""
        self.require_confirmation(require_confirm, operation)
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
        require_confirm: bool,
        operation: str,
        idempotency_key: str | None = None,
        extra_confirm_notice: str = "",
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        self.require_confirmation(require_confirm, operation, extra_notice=extra_confirm_notice)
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
        require_confirm: bool = False,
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
        self.require_confirmation(require_confirm, "run_factor_icir", extra_notice=notice)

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
        if status in {"failed", "cancelled", "error"}:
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
                if p_status in {"failed", "cancelled", "error"}:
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
        billing.get("quota_cost"),
        billing.get("amount"),
        qc.get("total_quota"),
        qc.get("amount"),
        scalar_qc,
        meta.get("quota_charged"),
        meta.get("total_quota"),
        data.get("quota_cost"),
        data.get("quota_charged"),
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
    return {
        "total_quota": total_quota,
        "search_quota": search_quota,
        "search_calls": search_calls,
        "balance_after": balance_after,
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

    raw_rid = payload.get("report_id")
    if isinstance(raw_rid, str) and raw_rid.strip():
        summary["exportable_report_id"] = raw_rid.strip()

    review = payload.get("review_artifact")
    review_dict = review if isinstance(review, Mapping) else {}
    raw_limits = review_dict.get("limitations")
    if isinstance(raw_limits, list):
        cleaned_limits = [str(x).strip() for x in raw_limits if x is not None and str(x).strip()]
        if cleaned_limits:
            summary["limitations"] = cleaned_limits

    raw_incomplete = review_dict.get("has_failed_required")
    if isinstance(raw_incomplete, bool):
        summary["has_incomplete_data"] = raw_incomplete

    raw_qc = payload.get("quota_consumed")
    if isinstance(raw_qc, Mapping):
        qc_amount = _to_int_or_none(raw_qc.get("amount"))
        qc_skipped = raw_qc.get("skipped") is True
        if qc_skipped or qc_amount == 0:
            summary["zero_quota_early_exit"] = True
            raw_msg = str(raw_qc.get("msg") or "").strip()
            summary["quota_note"] = (
                f"未扣减算力（{raw_msg}）" if raw_msg else "任务提前结束或跳过计费，本次未扣减算力。"
            )
    elif _to_int_or_none(raw_qc) == 0:
        summary["zero_quota_early_exit"] = True
        summary["quota_note"] = "本次未扣减算力。"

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

    x_labels = card.get("x_labels") or card.get("labels") or card.get("categories")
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


def expand_report_cards(markdown: str, cards: list[Mapping[str, Any]] | None) -> tuple[str, int]:
    """将报告正文中的 [[CARD:n]] 锚点替换为真实 Markdown 表格/结构化内容。"""
    text = str(markdown or "").replace("\r\n", "\n").replace("\r", "\n")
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


def extract_backtest_metrics(data: Mapping[str, Any]) -> dict[str, Any]:
    """统一提取回测三项核心评估指标（总收益、最大回撤、Sharpe）。"""
    return {
        "total_return": data.get("total_return"),
        "max_drawdown": data.get("max_drawdown"),
        "sharpe": data.get("sharpe"),
    }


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
    """按 detail_level 瘦身回测详情：summary 强制保留三指标与元信息，裁剪巨型逐日/持仓/成交数组。"""
    level = validate_detail_level(detail_level)
    if level == "full":
        return {"detail_level": "full", **dict(data)}
    trimmed: dict[str, int] = {}
    protected = frozenset({
        "total_return", "max_drawdown", "sharpe", "metrics_summary",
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


def slim_strategy_detail(data: Mapping[str, Any], detail_level: str = "summary") -> dict[str, Any]:
    """按 detail_level 瘦身策略详情：summary 保留元信息与摘要，裁剪巨型嵌套 AST/节点数组。"""
    level = validate_detail_level(detail_level)
    if level == "full":
        return {"detail_level": "full", **dict(data)}
    trimmed: dict[str, int] = {}
    protected = frozenset({
        "id501", "name", "strategy_name", "title", "description", "desc",
        "summary", "status", "type", "category", "period", "period_type",
        "stock_pool", "benchmark", "created_at", "updated_at", "tags", "version",
    })
    slimmed = _slim_mapping_recursive(
        data,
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


def _format_date_range_label(lo: str, hi: str) -> str:
    return f"数据日期：{lo}" if lo == hi else f"数据区间：{lo} ~ {hi}"


def extract_actual_date_label(payload: Mapping[str, Any]) -> str | None:
    """从后端真实返回体中稳健提取实际数据日期/区间标签（缺失返回 None，绝不猜测或编造）。

    优先级：
    1. 明确实际日期/区间字段（actual_*/start_time/end_time/start_date/end_date/target_date/trade_date/data_date/date），
       依次检索顶层、data、meta、groups 及 groups[].results[]；
    2. 仅当上述实际日期字段全部缺失时，回退至后端返回的 as_of_date（避免顶层基准日遮盖嵌套实际日期）。
    - 单日：返回 `数据日期：YYYY-MM-DD`
    - 区间：返回 `数据区间：YYYY-MM-DD ~ YYYY-MM-DD`
    """
    if not isinstance(payload, Mapping):
        return None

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
                return _format_date_range_label(found[0], found[1])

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
                return _format_date_range_label(lo, hi)

            row_ranges: list[tuple[str, str]] = []
            for g in raw_groups:
                if not isinstance(g, Mapping):
                    continue
                results = g.get("results")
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
                return _format_date_range_label(lo, hi)

    return None


def append_actual_date_to_summary(summary: str, payload: Mapping[str, Any]) -> str:
    """将后端实际数据日期/区间显式追加到 status_summary（已有同类文本时不重复追加）。"""
    date_label = extract_actual_date_label(payload)
    if not date_label:
        return summary
    if date_label in summary or "数据日期：" in summary or "数据区间：" in summary:
        return summary
    if summary.endswith("。"):
        return f"{summary[:-1]}，{date_label}。"
    return f"{summary}，{date_label}"


# 向下兼容旧类名。
GatewayClient = ZhiqiaoOpenClient
