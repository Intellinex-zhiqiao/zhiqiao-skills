"""直连智桥公网 API（https://api.zhiqiaocaijing.com）的异步客户端。"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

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
_CARD_ANCHOR_RE = re.compile(r"^[ \t]*\[\[CARD:(\d+)\]\][ \t]*$", re.MULTILINE)
_INT_STR_RE = re.compile(r"^-?\d+$")
_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")


def _redact_secrets(text: str, api_key: str | None = None) -> str:
    cleaned = str(text)
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    return _SK_TOKEN_RE.sub("[REDACTED]", cleaned)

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
        extra_confirm_notice: str = "",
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
        return await self.poll_job(job_id, status_path)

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
    ) -> dict[str, Any]:
        """发起公开因子 IC/IR 检验并轮询进度（收费：预留 5 算力，失败/取消扣 0，需 strategy:factor:run）。

        超时绝不重发创建 POST /quant/calIcr/，而是返回 task_id 与状态提示。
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

        deadline = time.monotonic() + self.poll.timeout_seconds
        try:
            while time.monotonic() < deadline:
                prog = await self.get_factor_icir_progress(task_id)
                p_status = str(prog.get("status") or "").strip().lower()
                if p_status in {"done", "succeeded", "completed"}:
                    return {"task_id": task_id, **prog, "status": "done"}
                if p_status in {"failed", "cancelled", "error"}:
                    raise JobFailedError({"task_id": task_id, **prog})
                await asyncio.sleep(self.poll.interval_seconds)
        except JobFailedError:
            raise
        except GatewayError as exc:
            # 轮询中途网络/HTTP 异常严禁重发创建 POST /quant/calIcr/，返回 task_id 与防重发提示。
            return {
                "status": "poll_error",
                "task_id": task_id,
                "poll_path": "/quant/calIcr/progress/",
                "stop_path": "/quant/calIcr/stop/",
                "error": _redact_secrets(str(exc), self._api_key),
                "message": "因子 IC/IR 任务已创建，但轮询进度中途发生异常；严禁自动重发创建请求以防重复扣费。",
                "hint": (
                    f"请凭 task_id={task_id} 查询 POST /quant/calIcr/progress/ 获取最新进度，"
                    "或调用 POST /quant/calIcr/stop/ 取消（取消退还全部预留算力，扣 0 算力）。"
                ),
            }

        # 超时严禁重发创建 POST /quant/calIcr/，返回 task_id 与状态提示。
        return {
            "status": "timeout",
            "task_id": task_id,
            "poll_path": "/quant/calIcr/progress/",
            "stop_path": "/quant/calIcr/stop/",
            "message": "轮询因子 IC/IR 任务超时；任务可能仍在服务端执行，严禁自动重发创建请求以防重复扣费。",
            "hint": (
                f"请凭 task_id={task_id} 查询 POST /quant/calIcr/progress/ 获取最新进度，"
                "或调用 POST /quant/calIcr/stop/ 取消（取消退还全部预留算力，扣 0 算力）。"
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


# 向下兼容旧类名。
GatewayClient = ZhiqiaoOpenClient
