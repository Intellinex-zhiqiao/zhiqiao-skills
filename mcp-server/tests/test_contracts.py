from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

# 13 项三段式 Scope 精确白名单（与主站 apiKeyApply/ 及开放平台文档严格一致）。
ALLOWED_SCOPES = {
    "strategy:config:read",
    "data:factor:read",
    "strategy:selection:run",
    "strategy:backtest:run",
    "strategy:backtest:read",
    "ai:report:run",
    "ai:report:read",
    "strategy:factor:read",
    "strategy:factor:run",
    "ml:model:read",
    "ml:task:run",
    "user:watchlist:read",
    "user:watchlist:write",
}


def _load_openapi() -> dict:
    return yaml.safe_load((REPO_ROOT / "openapi/openapi.yaml").read_text(encoding="utf-8"))


def _load_mcp_server():
    module_path = REPO_ROOT / "mcp-server/src/zhiqiao_open_mcp/server.py"
    spec = importlib.util.spec_from_file_location("zhiqiao_open_mcp.server", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_mcp_contracts() -> dict:
    return _load_mcp_server().TOOL_CONTRACTS


def test_openapi_document_parses_and_targets_public_domain() -> None:
    document = _load_openapi()
    assert document["openapi"].startswith("3.")
    assert document["info"]["version"] == "2.0.0"
    urls = [s["url"] for s in document["servers"]]
    assert urls == ["https://api.zhiqiaocaijing.com"]


def test_openapi_exposes_public_runtime_and_console_paths() -> None:
    paths = _load_openapi()["paths"]
    for expected in (
        "/vip/open/balance",
        "/zhiqiaoAgent/api/data/extract",
        "/zhiqiaoAgent/api/task/{task_id}/extract_detail",
        "/quant/data/catalog/",
        "/quant/data/query/",
        "/quant/listStrategiesBySession/",
        "/quant/loadStrategy/",
        "/zhiqiaoAgent/api/task/create",
        "/zhiqiaoAgent/api/task/{task_id}/status",
        "/zhiqiaoAgent/api/reports",
        "/zhiqiaoAgent/api/reports/{report_id}",
        "/zhiqiaoAgent/api/reports/{report_id}/pdf",
        "/zhiqiaoAgent/api/reports/{report_id}/docx",
        "/quant/selection/create/",
        "/quant/selection/status/",
        "/quant/backtest/start/",
        "/quant/backtest/history/list/",
        "/quant/backtest/history/detail/",
        "/quant/calIcr/",
        "/quant/calIcr/progress/",
        "/quant/calIcr/stop/",
        "/financeProgram/apiKeyApply/",
        "/financeProgram/apiKeyList/",
        "/financeProgram/apiKeyDelete/",
    ):
        assert expected in paths, expected


def test_openapi_declares_api_key_header_bearer_and_jwt_schemes() -> None:
    schemes = _load_openapi()["components"]["securitySchemes"]
    assert set(schemes) == {"ApiKeyHeader", "ApiKeyBearer", "JwtAuth"}
    assert schemes["ApiKeyHeader"]["name"] == "X-Api-Key"
    assert schemes["ApiKeyBearer"]["scheme"] == "bearer"


def test_openapi_scopes_use_13_three_segment_whitelist() -> None:
    document = _load_openapi()
    enum_scopes = set(document["components"]["schemas"]["Scope"]["enum"])
    assert len(enum_scopes) == 13
    assert enum_scopes == ALLOWED_SCOPES
    for path, methods in document["paths"].items():
        for method, spec in methods.items():
            if not isinstance(spec, dict):
                continue
            for scope in spec.get("x-required-scopes", []):
                assert scope in ALLOWED_SCOPES, f"{path} {method}: {scope}"


def test_mcp_tools_only_bind_available_operations() -> None:
    document = _load_openapi()
    paths = document["paths"]
    contracts = _load_mcp_contracts()
    assert set(contracts) == {
        "get_quota_balance",
        "list_data_catalog",
        "list_strategies",
        "load_strategy",
        "list_backtest_history",
        "get_backtest_detail",
        "query_data",
        "extract_data",
        "get_extract_detail",
        "generate_analysis_report",
        "export_report",
        "run_factor_icir",
    }
    for tool, contract in contracts.items():
        path = contract["path"]
        method = contract["method"]
        assert path in paths, f"{tool} -> {path} missing in OpenAPI"
        operation = paths[path][method]
        assert operation["operationId"] == contract["operation_id"], tool
        assert operation.get("x-availability") == "available", tool
        status_path = contract.get("status_path")
        if status_path:
            status_method = contract.get("status_method", "get")
            assert status_path in paths, f"{tool} status_path {status_path} missing"
            status_op = paths[status_path][status_method]
            assert status_op.get("x-availability") == "available", f"{tool} status_path not available"
        stop_path = contract.get("stop_path")
        if stop_path:
            assert stop_path in paths, f"{tool} stop_path {stop_path} missing"
            stop_op = paths[stop_path]["post"]
            assert stop_op.get("x-availability") == "available", f"{tool} stop_path not available"


def test_wave_b_available_vs_planned_boundary() -> None:
    document = _load_openapi()
    paths = document["paths"]
    for p in (
        "/quant/loadStrategy/",
        "/quant/backtest/history/list/",
        "/quant/backtest/history/detail/",
        "/quant/calIcr/",
        "/quant/calIcr/progress/",
        "/quant/calIcr/stop/",
    ):
        assert paths[p]["post"]["x-availability"] == "available", p

    assert paths["/quant/backtest/start/"]["post"]["x-availability"] == "planned"
    assert paths["/quant/selection/create/"]["post"]["x-availability"] == "planned"
    assert paths["/quant/selection/status/"]["get"]["x-availability"] == "planned"

    planned_scopes = {item["scope"] for item in document.get("x-planned-capabilities", [])}
    assert {
        "strategy:factor:read",
        "ml:model:read",
        "ml:task:run",
        "user:watchlist:read",
        "user:watchlist:write",
    }.issubset(planned_scopes)


def test_mcp_tool_inputs_match_openapi_request_schemas() -> None:
    document = _load_openapi()
    paths = document["paths"]
    schemas = document["components"]["schemas"]
    server_mod = _load_mcp_server()
    for tool_name, contract in server_mod.TOOL_CONTRACTS.items():
        operation = paths[contract["path"]][contract["method"]]
        request_body = operation.get("requestBody")
        if not request_body:
            continue
        content_schema = request_body["content"]["application/json"]["schema"]
        if "$ref" not in content_schema:
            continue
        schema = schemas[content_schema["$ref"].split("/")[-1]]
        fn = getattr(server_mod, tool_name)
        params = set(inspect.signature(fn).parameters) - {
            "require_confirm",
            "idempotency_key",
            "export_format",
            "output_path",
        }
        assert set(schema.get("required", [])).issubset(params), tool_name
        assert params.issubset(set(schema.get("properties", {}))), tool_name


def test_planned_capabilities_are_not_registered_as_mcp_tools() -> None:
    document = _load_openapi()
    planned_ops = {
        op["operationId"]
        for methods in document["paths"].values()
        for op in methods.values()
        if isinstance(op, dict) and op.get("x-availability") == "planned"
    }
    registered_ops = {c["operation_id"] for c in _load_mcp_contracts().values()}
    assert planned_ops.isdisjoint(registered_ops)


def test_repository_secret_scan_passes() -> None:
    module_path = REPO_ROOT / "scripts/scan_secrets.py"
    spec = importlib.util.spec_from_file_location("scan_secrets", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.scan() == []


def test_secret_scan_rules_cover_internal_leaks_banned_terms_and_allow_placeholders() -> None:
    module_path = REPO_ROOT / "scripts/scan_secrets.py"
    spec = importlib.util.spec_from_file_location("scan_secrets", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    samples = [
        ("192." + "168.1.10", "private IPv4"),
        ("gitlab" + ".zhiqiaoai.com/foo", "internal domain"),
        ("open" + ".zhiqiaocaijing.com/open/v1", "deprecated gateway domain"),
        ("E:/" + "workcode/demo", "local absolute path"),
        ("C:\\" + "Users\\dev\\file", "local absolute path"),
        ("repo open" + "_platform", "internal repo name"),
        ("repo zhiqiao" + "_agent", "internal repo name"),
        ("repo quant" + "_api", "internal repo name"),
        ("repo account" + "_backend", "internal repo name"),
        ("sk-" + "prod1234567890abcd", "sk API key"),
        ("eyJ" + "hbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c", "jwt token"),
        ("策略" + "市场入口", "compliance banned term"),
        ("承诺" + "收益保障", "compliance banned term"),
    ]
    for sample, expected_label in samples:
        hits = module.scan_text(sample, "sample.md")
        assert any(expected_label in hit for hit in hits), (sample, hits)

    safe_samples = [
        "ZHIQIAO_API_KEY=sk-REPLACE_ME",
        "sk-test-" + "key_value_001",
        "https://api.zhiqiaocaijing.com/zhiqiaoAgent/api/data/extract",
        "机器学习模型 / 运行机器学习（ml:model:read / ml:task:run）",
    ]
    for safe in safe_samples:
        assert module.scan_text(safe, "safe.md") == [], safe


def test_mcp_instructions_and_skill_md_include_attribution_and_super_board_guidance() -> None:
    server_mod = _load_mcp_server()
    instructions = server_mod.mcp.instructions or ""
    assert "数据来源：智桥财经（https://www.zhiqiaoai.com）" in instructions
    assert "https://www.zhiqiaoai.com" in instructions
    assert "超级看板" in instructions
    assert "only once" in instructions

    skill_md = (REPO_ROOT / "skills/zhiqiao-skills/SKILL.md").read_text(encoding="utf-8")
    assert "## 合规与引用" in skill_md
    compliance_section = skill_md.split("## 合规与引用", 1)[1]
    assert "数据来源：智桥财经（https://www.zhiqiaoai.com）" in compliance_section
    assert "https://www.zhiqiaoai.com" in compliance_section
    assert "超级看板" in compliance_section
    assert "附 1 次" in compliance_section

    # 校验 MCP 与 CLI 的 attribution 元数据完全一致且独立副本
    from zhiqiao_open_mcp.client import build_attribution as mcp_build_attribution

    cli_path = REPO_ROOT / "skills/zhiqiao-skills/scripts/zhiqiao_api.py"
    spec = importlib.util.spec_from_file_location("zhiqiao_api_contract_check", cli_path)
    assert spec and spec.loader
    cli_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_mod)

    mcp_attr = mcp_build_attribution()
    cli_attr = cli_mod.build_attribution()
    assert mcp_attr == cli_attr
    assert mcp_attr["source"] == "智桥财经"
    assert mcp_attr["website"] == "https://www.zhiqiaoai.com"
    assert "https://www.zhiqiaoai.com" in mcp_attr["tip"]
    assert "超级看板" in mcp_attr["tip"]
    mcp_attr["source"] = "mutated"
    assert mcp_build_attribution()["source"] == "智桥财经"
    cli_attr["source"] = "mutated"
    assert cli_mod.build_attribution()["source"] == "智桥财经"
