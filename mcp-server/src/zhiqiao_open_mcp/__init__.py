"""智桥开放套件 MCP 服务。"""

from __future__ import annotations

from typing import Any

from .client import (
    ATTRIBUTION_SOURCE,
    ATTRIBUTION_TIP,
    ATTRIBUTION_WEBSITE,
    CONVERSATION_TIP,
    REPORT_PREVIEW_MAX_CHARS,
    ApiError,
    ConfirmationRequiredError,
    GatewayClient,
    GatewayError,
    JobFailedError,
    JobTimeoutError,
    PollConfig,
    ProgressCallback,
    ZhiqiaoOpenClient,
    append_actual_date_to_summary,
    build_attribution,
    build_billing_summary,
    build_execution_summary,
    expand_report_cards,
    extract_actual_date_label,
    extract_backtest_metrics,
    format_metric_value,
    generate_conversation_id,
    redact_secrets,
    slim_backtest_detail,
    slim_factor_icir,
    slim_query_data,
    slim_report_text,
    slim_reports_list,
    slim_strategy_detail,
    validate_conversation_id,
    validate_detail_level,
    validate_export_path,
    validate_report_id,
)

_SERVER_LAZY_EXPORTS = frozenset({
    "TOOL_CONTRACTS",
    "ask_zhiqiao_agent",
    "get_agent_task_status",
    "list_reports",
    "get_factor_icir_progress",
    "stop_factor_icir",
})


def __getattr__(name: str) -> Any:
    if name in _SERVER_LAZY_EXPORTS:
        from . import server

        return getattr(server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ATTRIBUTION_SOURCE",
    "ATTRIBUTION_TIP",
    "ATTRIBUTION_WEBSITE",
    "CONVERSATION_TIP",
    "REPORT_PREVIEW_MAX_CHARS",
    "TOOL_CONTRACTS",
    "ApiError",
    "ConfirmationRequiredError",
    "GatewayClient",
    "GatewayError",
    "JobFailedError",
    "JobTimeoutError",
    "PollConfig",
    "ProgressCallback",
    "ZhiqiaoOpenClient",
    "append_actual_date_to_summary",
    "ask_zhiqiao_agent",
    "build_attribution",
    "build_billing_summary",
    "build_execution_summary",
    "expand_report_cards",
    "extract_actual_date_label",
    "extract_backtest_metrics",
    "format_metric_value",
    "generate_conversation_id",
    "get_agent_task_status",
    "get_factor_icir_progress",
    "list_reports",
    "redact_secrets",
    "slim_backtest_detail",
    "slim_factor_icir",
    "slim_query_data",
    "slim_report_text",
    "slim_reports_list",
    "slim_strategy_detail",
    "stop_factor_icir",
    "validate_conversation_id",
    "validate_detail_level",
    "validate_export_path",
    "validate_report_id",
]
