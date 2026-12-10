"""直连智桥公网 API（https://api.zhiqiaocaijing.com）的异步客户端。"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Mapping

import httpx

DEFAULT_BASE_URL = "https://api.zhiqiaocaijing.com"
TERMINAL_SUCCESS_STATES = {"succeeded", "completed", "partial"}
TERMINAL_FAILURE_STATES = {"failed", "cancelled", "expired"}
TERMINAL_JOB_STATES = TERMINAL_FAILURE_STATES
API_KEY_PREFIX = "sk-"
DEFAULT_AUTH_SCHEME = "x-api-key"

_VALID_AUTH_SCHEMES = {"x-api-key", "bearer"}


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
    if status_code == 503 or lower in {
        "api_key_verify_unavailable",
        "quota_service_unavailable",
        "idempotency_unavailable",
        "idempotency_service_unavailable",
        "upstream_unavailable",
    }:
        return "upstream_unavailable"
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
    - API Key 环境变量优先读 `ZHIQIAO_API_KEY`，向下兼容 `ZHIQIAO_OPEN_API_KEY`；前缀要求 `sk-`。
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
        self._api_key = (
            api_key
            or os.getenv("ZHIQIAO_API_KEY")
            or os.getenv("ZHIQIAO_OPEN_API_KEY")
        )
        if not self._api_key:
            raise ValueError("ZHIQIAO_API_KEY (or ZHIQIAO_OPEN_API_KEY) is required")
        if not self._api_key.startswith(API_KEY_PREFIX):
            raise ValueError("API key must start with sk-")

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
    def require_confirmation(require_confirm: bool, operation: str) -> None:
        if require_confirm is not True:
            raise ConfirmationRequiredError(
                f"{operation} is billable or mutating; set require_confirm=true after user approval"
            )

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

        if response.is_error:
            self._raise_api_error(response)

        if response.status_code == 204:
            return {}
        try:
            payload = response.json()
        except ValueError as exc:
            raise GatewayError(f"gateway returned non-JSON response (HTTP {response.status_code})") from exc
        return payload if isinstance(payload, dict) else {"data": payload}

    @staticmethod
    def _raise_api_error(response: httpx.Response) -> None:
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
            code,
            message,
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

    async def poll_job(self, job_id: str, status_path: str) -> dict[str, Any]:
        deadline = time.monotonic() + self.poll.timeout_seconds
        formatted_path = status_path.format(job_id=job_id, task_id=job_id)
        while time.monotonic() < deadline:
            response = await self.request("GET", formatted_path)
            job = self._data(response)
            status = str(job.get("status") or "").strip().lower()
            if status in TERMINAL_SUCCESS_STATES:
                return job
            if status in TERMINAL_FAILURE_STATES:
                raise JobFailedError(job)
            await asyncio.sleep(self.poll.interval_seconds)
        raise JobTimeoutError(f"job {job_id} did not finish before timeout")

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
    ) -> dict[str, Any]:
        self.require_confirmation(require_confirm, operation)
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
        return await self.poll_job(job_id, status_path)


# 向下兼容旧类名。
GatewayClient = ZhiqiaoOpenClient
