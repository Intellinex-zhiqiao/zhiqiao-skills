from __future__ import annotations

import importlib.util
import inspect
import re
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
        "/zhiqiaoAgent/api/task/{task_id}/extract_detail/export",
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
    for removed_planned in (
        "/quant/selection/create/",
        "/quant/selection/status/",
        "/quant/backtest/start/",
    ):
        assert removed_planned not in paths, removed_planned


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
        "export_extract_csv",
        "ask_zhiqiao_agent",
        "get_agent_task_status",
        "list_reports",
        "export_report",
        "run_factor_icir",
        "get_factor_icir_progress",
        "stop_factor_icir",
    }
    assert "generate_analysis_report" not in contracts
    assert "get_report_status" not in contracts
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
    assert len(paths) == 22
    assert "x-planned-capabilities" not in document
    for p, methods in paths.items():
        for m, op in methods.items():
            if isinstance(op, dict):
                assert op.get("x-availability") != "planned", f"{p} {m} must not be planned"
    for p in (
        "/quant/loadStrategy/",
        "/quant/backtest/history/list/",
        "/quant/backtest/history/detail/",
        "/quant/calIcr/",
        "/quant/calIcr/progress/",
        "/quant/calIcr/stop/",
    ):
        assert paths[p]["post"]["x-availability"] == "available", p

    roadmap = (REPO_ROOT / "docs/roadmap.md").read_text(encoding="utf-8")
    for moved in (
        "/quant/backtest/start/",
        "/quant/selection/create/",
        "/quant/selection/status/",
        "strategy:factor:read",
        "ml:model:read",
        "ml:task:run",
        "user:watchlist:read",
        "user:watchlist:write",
    ):
        assert moved in roadmap, moved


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
            "dry_run",
            "idempotency_key",
            "export_format",
            "output_path",
            "wait",
            "detail_level",
            "max_rows_preview",
            "include_full_text",
            "ctx",
        }
        assert set(schema.get("required", [])).issubset(params), tool_name
        assert params.issubset(set(schema.get("properties", {}))), tool_name


def test_openapi_create_analysis_task_supports_conversation_id_and_additional_properties_false() -> None:
    document = _load_openapi()
    schema = document["components"]["schemas"]["CreateAnalysisTaskRequest"]
    assert schema.get("additionalProperties") is False
    conv = schema["properties"]["conversation_id"]
    assert conv["type"] == "string"
    assert conv["pattern"] == r"^[A-Za-z0-9_-]{1,64}$"


def test_all_17_mcp_tools_declare_accurate_tool_annotations() -> None:
    server_mod = _load_mcp_server()
    tools = {t.name: t for t in server_mod.mcp._tool_manager.list_tools()}
    assert set(tools) == set(server_mod.TOOL_CONTRACTS)
    assert len(tools) == 17
    assert "generate_analysis_report" not in tools
    assert "get_report_status" not in tools

    readonly_tools = {
        "get_quota_balance",
        "list_data_catalog",
        "list_strategies",
        "load_strategy",
        "list_backtest_history",
        "get_backtest_detail",
        "get_extract_detail",
        "get_agent_task_status",
        "list_reports",
        "get_factor_icir_progress",
    }
    free_mutating_tools = {"export_report", "export_extract_csv", "stop_factor_icir"}
    paid_action_tools = {
        "query_data",
        "extract_data",
        "ask_zhiqiao_agent",
        "run_factor_icir",
    }
    assert len(readonly_tools) == 10
    assert len(free_mutating_tools) == 3
    assert len(paid_action_tools) == 4
    assert readonly_tools | free_mutating_tools | paid_action_tools == set(tools)

    for name, tool in tools.items():
        ann = tool.annotations
        assert ann is not None, f"{name} missing ToolAnnotations"
        assert ann.destructiveHint is False, name
        assert ann.openWorldHint is True, name
        if name in readonly_tools:
            assert ann.readOnlyHint is True, name
            assert ann.idempotentHint is True, name
        elif name in free_mutating_tools:
            assert ann.readOnlyHint is False, name
            assert ann.idempotentHint is True, name
        else:
            assert ann.readOnlyHint is False, name
            assert ann.idempotentHint is False, name
        assert "ctx" not in (tool.parameters or {}).get("properties", {}), f"{name} leaked ctx"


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
        ("git" + "lab" + ".zhiqiaoai.com/foo", "internal domain"),
        ("open" + ".zhiqiaocaijing.com/open/v1", "deprecated gateway domain"),
        ("E" + ":/" + "work" + "code/demo", "local absolute path"),
        ("C:\\" + "Us" + "ers\\dev\\file", "local absolute path"),
        ("repo open" + "_platform", "internal repo name"),
        ("repo zhiqiao" + "_agent", "internal repo name"),
        ("path/zhiqiao" + "_agent/src", "internal repo name"),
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
        "ZHIQIAO_API_KEY=" + "sk-" + "REPLACE_ME",
        "sk-test-" + "key_value_001",
        "https://api.zhiqiaocaijing.com/zhiqiaoAgent/api/data/extract",
        "机器学习模型 / 运行机器学习（ml:model:read / ml:task:run）",
        "MCP tool ask_zhiqiao_agent",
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


def test_update_check_guidance_and_mcp_reload_reminder_in_docs() -> None:
    skill_md = (REPO_ROOT / "skills/zhiqiao-skills/SKILL.md").read_text(encoding="utf-8")
    readme_md = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    # SKILL.md SOP 第 0 步：新会话首次调用前自检更新 + MCP 重载提醒
    assert "## 标准作业流程（SOP）" in skill_md
    sop_body = skill_md.split("## 标准作业流程（SOP）", 1)[1].split("## ", 1)[0]
    assert "0. **新会话首次调用前自检更新" in sop_body
    assert "git pull --ff-only" in sop_body
    assert "自动跳过" in sop_body
    assert "绝不阻塞" in sop_body
    assert "重启/重载本地 MCP 进程" in sop_body

    # README.md：新会话首次调用前自检更新 + MCP 重载提醒
    assert "git pull --ff-only" in readme_md
    assert "新会话首次调用前" in readme_md
    assert "自动跳过" in readme_md
    assert "绝不阻塞" in readme_md
    assert "重启/重载本地 MCP 进程" in readme_md


def test_query_data_vs_extract_data_hard_routing_in_mcp_and_skill() -> None:
    server_mod = _load_mcp_server()
    instructions = server_mod.mcp.instructions or ""
    assert "query_data" in instructions
    assert "extract_data" in instructions
    assert "ask_zhiqiao_agent" in instructions
    assert "NEVER call query_data" in instructions
    assert "full-market conditional screening" in instructions

    q_doc = server_mod.query_data.__doc__ or ""
    assert "全市场条件筛选" in q_doc
    assert "复杂衍生因子" in q_doc
    assert "严禁调用 query_data" in q_doc
    assert "ask_zhiqiao_agent" in q_doc
    assert "extract_data" in q_doc

    e_doc = server_mod.extract_data.__doc__ or ""
    assert "全市场条件筛选" in e_doc
    assert "复杂衍生因子" in e_doc
    assert "严禁调用 query_data" in e_doc
    assert "批量取数专用入口" in e_doc
    assert "ask_zhiqiao_agent" in e_doc

    skill_md = (REPO_ROOT / "skills/zhiqiao-skills/SKILL.md").read_text(encoding="utf-8")
    assert "全市场条件筛选" in skill_md
    assert "复杂衍生因子" in skill_md
    assert "严禁调用 `query_data`" in skill_md
    assert "ask_zhiqiao_agent" in skill_md
    assert "批量取数专用入口" in skill_md


def test_ask_zhiqiao_agent_primary_entrypoint_routing_priority() -> None:
    """校验三层入口优先级：ask_zhiqiao_agent #1 首选，extract_data 批量取数专用，query_data 精确 id6 少标的。"""
    server_mod = _load_mcp_server()
    instructions = server_mod.mcp.instructions or ""
    assert "PRIMARY #1 ENTRYPOINT — ask_zhiqiao_agent" in instructions
    assert "BATCH DATA EXTRACTION — extract_data" in instructions
    assert "EXACT ID6 SMALL-BATCH TIME-SERIES — query_data" in instructions

    a_doc = server_mod.ask_zhiqiao_agent.__doc__ or ""
    assert "默认 #1 首选总入口" in a_doc
    assert "盘中实时" in a_doc
    assert "0 扣费" in a_doc
    assert "query_data 或 extract_data" in a_doc

    e_doc = server_mod.extract_data.__doc__ or ""
    assert "批量取数专用入口" in e_doc
    assert "#1 首选总入口 ask_zhiqiao_agent" in e_doc

    q_doc = server_mod.query_data.__doc__ or ""
    assert "已知精确 id6 的少量标的时序查询" in q_doc

    llms_txt = (REPO_ROOT / "llms.txt").read_text(encoding="utf-8")
    assert len(llms_txt.splitlines()) <= 80
    assert "Default #1 entrypoint is `ask_zhiqiao_agent`" in llms_txt
    assert llms_txt.index("/zhiqiaoAgent/api/task/create") < llms_txt.index("/zhiqiaoAgent/api/data/extract")

    skill_md = (REPO_ROOT / "skills/zhiqiao-skills/SKILL.md").read_text(encoding="utf-8")
    assert "默认 #1 首选总入口" in skill_md
    assert "批量取数专用入口" in skill_md
    assert "已知精确 `id6` 少标的时序查询" in skill_md

    doc = _load_openapi()
    task_op = doc["paths"]["/zhiqiaoAgent/api/task/create"]["post"]
    ext_op = doc["paths"]["/zhiqiaoAgent/api/data/extract"]["post"]
    assert "#1 首选总入口" in task_op["summary"]
    assert "0 扣费" in task_op["description"]
    assert "批量取数专用入口" in ext_op["summary"]
    assert "/zhiqiaoAgent/api/task/create" in ext_op["description"]

    roadmap = (REPO_ROOT / "docs/roadmap.md").read_text(encoding="utf-8")
    assert "ask_zhiqiao_agent" in roadmap
    assert "/zhiqiaoAgent/api/task/create" in roadmap


def test_forbid_deleting_user_time_phrases_in_mcp_skill_and_readme() -> None:
    server_mod = _load_mcp_server()
    instructions = server_mod.mcp.instructions or ""
    assert "extract_data" in instructions and "ask_zhiqiao_agent" in instructions
    assert "NEVER rewrite or delete time words" in instructions
    assert "昨日涨幅 > 5%" in instructions
    assert "涨跌幅大于 5%" in instructions
    assert "as_of_date" in instructions
    for phrase in ("昨日", "今日", "上周五", "2026-12-11", "近5个交易日"):
        assert phrase in instructions, phrase

    e_doc = server_mod.extract_data.__doc__ or ""
    assert "禁删用户时间词" in e_doc
    assert "昨日涨幅 > 5%" in e_doc
    assert "涨跌幅大于 5%" in e_doc
    assert "as_of_date" in e_doc
    for phrase in ("昨日", "今日", "上周五", "2026-12-11", "近5个交易日"):
        assert phrase in e_doc, phrase

    a_doc = server_mod.ask_zhiqiao_agent.__doc__ or ""
    assert "禁删用户时间词" in a_doc
    assert "昨日涨幅 > 5%" in a_doc
    assert "涨跌幅大于 5%" in a_doc
    for phrase in ("昨日", "今日", "上周五", "2026-12-11", "近5个交易日"):
        assert phrase in a_doc, phrase

    for rel_path in ("skills/zhiqiao-skills/SKILL.md", "README.md"):
        content = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert "禁删用户时间词" in content, rel_path
        assert "昨日涨幅 > 5%" in content, rel_path
        assert "涨跌幅大于 5%" in content, rel_path
        assert "as_of_date" in content, rel_path
        for phrase in ("昨日", "今日", "上周五", "2026-12-11", "近5个交易日"):
            assert phrase in content, (rel_path, phrase)


def test_agents_md_llms_txt_and_402_guidance_contracts() -> None:
    guidance = (
        "当前账号算力不足，请前往智桥官网（https://www.zhiqiaoai.com）"
        "登录账号进行算力充值或升级套餐，充值后即可继续调用。"
    )
    for filename in ("AGENTS.md", "llms.txt"):
        text = (REPO_ROOT / filename).read_text(encoding="utf-8")
        lines = text.splitlines()
        assert len(lines) <= 80, f"{filename} has {len(lines)} lines (>80)"
        assert "https://api.zhiqiaocaijing.com/zhiqiaoAgent/api/data/extract" in text
        assert "https://api.zhiqiaocaijing.com/zhiqiaoAgent/api/task/create" in text
        assert "/zhiqiaoAgent/api/task/{task_id}/status" in text
        assert "X-Api-Key" in text
        assert "code" in text and "name" in text
        assert guidance in text

    skill_md = (REPO_ROOT / "skills/zhiqiao-skills/SKILL.md").read_text(encoding="utf-8")
    assert guidance in skill_md
    server_mod = _load_mcp_server()
    assert guidance in (server_mod.mcp.instructions or "")


def test_try_first_fallback_only_on_error_and_six_examples_in_all_entry_docs() -> None:
    server_mod = _load_mcp_server()
    targets: dict[str, str] = {
        "AGENTS.md": (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8"),
        "llms.txt": (REPO_ROOT / "llms.txt").read_text(encoding="utf-8"),
        "skills/zhiqiao-skills/SKILL.md": (REPO_ROOT / "skills/zhiqiao-skills/SKILL.md").read_text(encoding="utf-8"),
        "README.md": (REPO_ROOT / "README.md").read_text(encoding="utf-8"),
        "FastMCP instructions": server_mod.mcp.instructions or "",
    }
    six_examples = (
        "昨日涨幅超过5%的股票",
        "最近5分钟涨幅超过1%的股票",
        "最近一个交易日成交额前10的股票",
        "PE低于20且ROE大于15%的A股",
        "茅台近20日均线偏离度",
        "快速体检贵州茅台近期估值与财报",
    )
    for name, text in targets.items():
        assert "Try-First, Fallback-Only-On-Error" in text or "TRY-FIRST, FALLBACK-ONLY-ON-ERROR" in text, name
        assert "先用智桥实调，仅真实报错才切源" in text, name
        assert "list_data_catalog" in text, name
        assert "extract_data" in text and "ask_zhiqiao_agent" in text, name
        for ex in six_examples:
            assert ex in text, (name, ex)
    assert len(targets["AGENTS.md"].splitlines()) <= 80
    assert len(targets["llms.txt"].splitlines()) <= 80


def test_no_dlp_sk_placeholder_tokens_in_public_files() -> None:
    """防回归：所有公开文档/示例/OpenAPI/Skill/生产脚本中严禁出现会触发第三方 DLP 误报的 sk- 占位串。"""
    dlp_patterns = [
        ("legacy placeholder your", re.compile(r"\b" + "sk-" + "your-", re.IGNORECASE)),
        ("legacy placeholder replace", re.compile(r"\b" + "sk-" + r"replace[_-]?me\b", re.IGNORECASE)),
        ("legacy placeholder dots", re.compile(r"\b" + "sk-" + r"\.\.\.")),
        ("legacy placeholder xxx", re.compile(r"\b" + "sk-" + r"x{3,}\b", re.IGNORECASE)),
        ("X-Api-Key literal prefix", re.compile(r"X-Api-Key\s*:\s*['\"]?" + "sk-", re.IGNORECASE)),
        ("Bearer literal prefix", re.compile(r"Bearer\s+" + "sk-", re.IGNORECASE)),
        ("export literal prefix", re.compile(r"export\s+ZHIQIAO_API_KEY\s*=\s*['\"]?" + "sk-", re.IGNORECASE)),
    ]
    public_files = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "mcp-server/README.md",
        REPO_ROOT / "AGENTS.md",
        REPO_ROOT / "llms.txt",
        REPO_ROOT / ".env.example",
        REPO_ROOT / "CHANGELOG.md",
        REPO_ROOT / "setup_key.py",
        REPO_ROOT / "openapi/openapi.yaml",
        REPO_ROOT / "skills/zhiqiao-skills/SKILL.md",
        *sorted((REPO_ROOT / "docs").glob("*.md")),
        *sorted((REPO_ROOT / "examples").rglob("*")),
        *sorted((REPO_ROOT / "mcp-server/src/zhiqiao_open_mcp").glob("*.py")),
        *sorted((REPO_ROOT / "skills/zhiqiao-skills/scripts").glob("*.py")),
    ]
    hits: list[str] = []
    for path in public_files:
        if not path.is_file() or "__pycache__" in path.parts or path.suffix.lower() in {".pyc", ".pyo"}:
            continue
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO_ROOT).as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            for label, pat in dlp_patterns:
                if pat.search(line):
                    hits.append(f"{rel}:{lineno}: {label}: {line.strip()}")
    assert hits == [], "\n".join(hits)


def test_public_docs_capability_routing_and_tiered_billing_contracts() -> None:
    """校验能力分流文案、算力确认分级、1A 阶梯计费与 10,000 行免费 CSV 导出文档同步。"""
    agents_md = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    llms_txt = (REPO_ROOT / "llms.txt").read_text(encoding="utf-8")
    readme_md = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    skill_md = (REPO_ROOT / "skills/zhiqiao-skills/SKILL.md").read_text(encoding="utf-8")
    bootstrap_md = (REPO_ROOT / "docs/bootstrap-prompt.md").read_text(encoding="utf-8")

    assert len(agents_md.splitlines()) <= 80
    assert len(llms_txt.splitlines()) <= 80
    assert "0 算力自检与常规低消耗取数（1~3 算力）直接执行不打断" in agents_md
    assert "首次本机安装/存 Key" in agents_md
    assert "具备本机终端 + Python" in agents_md
    assert "仅纯网页无终端环境才走 HTTPS POST" in agents_md
    assert "具备本机终端 + Python" in readme_md
    assert "具备本机终端 + Python" in bootstrap_md

    for doc_name, content in (
        ("README.md", readme_md),
        ("SKILL.md", skill_md),
        ("AGENTS.md", agents_md),
    ):
        assert "export_extract_csv" in content, doc_name
        assert "10,000" in content, doc_name
        assert "200" in content and "500" in content and "20" in content, doc_name

    assert "export_extract_csv" in llms_txt
    assert "10,000" in llms_txt
    assert "200x5" in llms_txt and "+1/500" in llms_txt and "cap 20" in llms_txt

    quickstart_md = (REPO_ROOT / "docs/quickstart.md").read_text(encoding="utf-8")
    dead_mirror = "git" + "ee.com"
    for doc_name, content in (
        ("README.md", readme_md),
        ("AGENTS.md", agents_md),
        ("llms.txt", llms_txt),
        ("docs/quickstart.md", quickstart_md),
        ("docs/bootstrap-prompt.md", bootstrap_md),
        ("skills/zhiqiao-skills/SKILL.md", skill_md),
    ):
        assert dead_mirror not in content.lower(), doc_name
        assert "https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/llms.txt" in content, doc_name
        assert "https://github.com/Intellinex-zhiqiao/zhiqiao-skills" in content, doc_name


def test_public_docs_hard_limits_tushare_batching_and_rate_limits() -> None:
    """校验 5 处公开文档同步声明单次硬上限、Tushare 分批循环范式与真实限流规则，且全公开文档 0 死链。"""
    dead_mirror = "git" + "ee.com"
    target_paths = (
        "README.md",
        "llms.txt",
        "AGENTS.md",
        "skills/zhiqiao-skills/SKILL.md",
        "openapi/openapi.yaml",
    )
    for rel_path in target_paths:
        content = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert dead_mirror not in content.lower(), rel_path
        for token in (
            "5 QPS",
            "5 次/秒",
            "user_id",
            "10,000",
            "Tushare",
            "export_extract_csv",
            "54s",
            "429",
            "2/2/3/5/8",
            "<=2",
            "0.3~0.5s",
            "30 天 × 10 指标 × 20 股",
        ):
            assert token in content, (rel_path, token)
    for extra_doc in sorted((REPO_ROOT / "docs").glob("*.md")):
        assert dead_mirror not in extra_doc.read_text(encoding="utf-8").lower(), extra_doc.name


def test_extract_data_not_for_boundary_and_primary_agent_alignment() -> None:
    """校验 6 处文档/契约统一声明 extract_data 严禁边界、#1 首选 ask_zhiqiao_agent 与头号正例，且无旧冲突文案。"""
    server_mod = _load_mcp_server()
    instructions = server_mod.mcp.instructions or ""
    extract_doc = server_mod.extract_data.__doc__ or ""
    agent_doc = server_mod.ask_zhiqiao_agent.__doc__ or ""
    skill_md = (REPO_ROOT / "skills/zhiqiao-skills/SKILL.md").read_text(encoding="utf-8")
    llms_txt = (REPO_ROOT / "llms.txt").read_text(encoding="utf-8")
    agents_md = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    readme_md = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    openapi_text = (REPO_ROOT / "openapi/openapi.yaml").read_text(encoding="utf-8")
    openapi_doc = _load_openapi()
    ext_op_desc = openapi_doc["paths"]["/zhiqiaoAgent/api/data/extract"]["post"]["description"]
    task_op_desc = openapi_doc["paths"]["/zhiqiaoAgent/api/task/create"]["post"]["description"]

    # 行数硬约束
    assert len(llms_txt.splitlines()) <= 80
    assert len(agents_md.splitlines()) <= 80

    headline_example = "统计近30日首板进2板概率、次日平均涨幅及上涨概率"
    not_for_tokens = (
        "NOT FOR",
        "统计概率",
        "胜率",
        "晋级率",
        "次日平均涨幅",
        "策略回测统计",
        "原因归因",
        "研究结论",
    )

    # 1) 6 处均具备 NOT FOR / 严禁使用边界 + 头号正例 + 严禁误用 extract_data
    six_surfaces: dict[str, str] = {
        "FastMCP.instructions": instructions,
        "extract_data.__doc__": extract_doc,
        "skills/zhiqiao-skills/SKILL.md": skill_md,
        "llms.txt": llms_txt,
        "AGENTS.md": agents_md,
        "README.md": readme_md,
        "openapi/openapi.yaml (/data/extract)": ext_op_desc,
    }
    for name, text in six_surfaces.items():
        for tok in not_for_tokens:
            assert tok in text, (name, tok)
        assert "严禁" in text, name
        assert "ask_zhiqiao_agent" in text, name
        assert "CSV" in text, name

    # 2) 头号正例在 6 处均体现（server.py / SKILL.md / llms.txt / AGENTS.md / README.md / openapi.yaml）
    for name, text in (
        ("FastMCP.instructions", instructions),
        ("extract_data.__doc__", extract_doc),
        ("ask_zhiqiao_agent.__doc__", agent_doc),
        ("skills/zhiqiao-skills/SKILL.md", skill_md),
        ("llms.txt", llms_txt),
        ("AGENTS.md", agents_md),
        ("README.md", readme_md),
        ("openapi.yaml (/data/extract)", ext_op_desc),
        ("openapi.yaml (/task/create)", task_op_desc),
    ):
        assert headline_example in text, name

    # 3) AGENTS.md / README.md / llms.txt 入口顺序统一：#1 首选 ask_zhiqiao_agent（/task/create）在 /data/extract 之前
    assert agents_md.index("/zhiqiaoAgent/api/task/create") < agents_md.index("/zhiqiaoAgent/api/data/extract")
    assert readme_md.index("/zhiqiaoAgent/api/task/create") < readme_md.index("/zhiqiaoAgent/api/data/extract")
    assert llms_txt.index("/zhiqiaoAgent/api/task/create") < llms_txt.index("/zhiqiaoAgent/api/data/extract")
    assert "#1 首选 ask_zhiqiao_agent" in agents_md
    assert "#1 首选 ask_zhiqiao_agent" in readme_md

    # README 核心主入口表中 ask_zhiqiao_agent 排在 extract_data 之前
    core_table = readme_md.split("### 核心主入口", 1)[1].split("<details>", 1)[0]
    assert core_table.index("`ask_zhiqiao_agent`") < core_table.index("`extract_data`")

    # 4) 彻底清除诱使弱模型盲打 extract_data 的旧冲突文案
    assert "第一步必须直接调用 `extract_data`（数据/筛选类）" not in agents_md
    assert "全市场条件筛选或复杂衍生因子**必须直接调 `extract_data`**" not in agents_md
    assert "### 入口 1：结构化取数" not in agents_md
    assert "# 主入口 1：结构化取数" not in readme_md
    assert "其中全市场条件筛选与衍生因子取数请直接使用 `extract_data`" not in readme_md
    assert "openapi: 3.1.0" in openapi_text


def test_version_0_2_0_and_update_check_rule_contracts() -> None:
    """校验 0.2.0 版本号、Kit-Version、CHANGELOG 与 4 份文档的 24h 更新检查规则一致。"""
    import zhiqiao_open_mcp

    pyproject = (REPO_ROOT / "mcp-server/pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.2.0"' in pyproject
    assert zhiqiao_open_mcp.__version__ == "0.2.0"
    assert "__version__" in zhiqiao_open_mcp.__all__

    cli_path = REPO_ROOT / "skills/zhiqiao-skills/scripts/zhiqiao_api.py"
    cli_text = cli_path.read_text(encoding="utf-8")
    assert '__version__ = "0.2.0"' in cli_text
    assert "KIT_VERSION = __version__" in cli_text

    llms_txt = (REPO_ROOT / "llms.txt").read_text(encoding="utf-8")
    agents_md = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    readme_md = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    skill_md = (REPO_ROOT / "skills/zhiqiao-skills/SKILL.md").read_text(encoding="utf-8")
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

    assert len(llms_txt.splitlines()) <= 80
    assert len(agents_md.splitlines()) <= 80
    assert "Kit-Version: 0.2.0" in llms_txt

    for name, doc in (
        ("llms.txt", llms_txt),
        ("AGENTS.md", agents_md),
        ("README.md", readme_md),
        ("SKILL.md", skill_md),
    ):
        assert "https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/llms.txt" in doc, name
        assert "24" in doc and "git fetch" in doc, name
        assert "征得" in doc or "consent" in doc, name

    assert "## [0.2.0] - 2026-12-17" in changelog
    for tok in (
        "export_extract_csv",
        "10,000",
        "1A",
        "5 QPS",
        "Tushare",
        "zhiqiao-skills.zip",
        "_update_notice",
        "ask_zhiqiao_agent",
        "NOT FOR",
    ):
        assert tok in changelog, tok


def test_mcp_pyproject_readme_and_mcp_version_pin() -> None:
    """锁定 mcp-server/pyproject.toml 的 readme 不越界且位于同目录，并限制 mcp<2。"""
    import sys

    from packaging.requirements import Requirement
    from packaging.version import Version

    pyproject_dir = REPO_ROOT / "mcp-server"
    raw = (pyproject_dir / "pyproject.toml").read_text(encoding="utf-8")

    if sys.version_info >= (3, 11):
        import tomllib

        project = tomllib.loads(raw)["project"]
        readme_val = project["readme"]
        dependencies = project["dependencies"]
    else:
        readme_match = re.search(r'(?m)^readme\s*=\s*"([^"]+)"', raw)
        assert readme_match, "missing project.readme in pyproject.toml"
        readme_val = readme_match.group(1)
        deps_match = re.search(r"(?ms)^dependencies\s*=\s*\[(.*?)\]", raw)
        assert deps_match, "missing project.dependencies in pyproject.toml"
        dependencies = re.findall(r'"([^"]+)"', deps_match.group(1))

    assert isinstance(readme_val, str) and readme_val, readme_val
    assert ".." not in Path(readme_val).parts, f"readme must not escape project dir: {readme_val}"
    assert not Path(readme_val).is_absolute(), f"readme must be relative: {readme_val}"
    readme_path = (pyproject_dir / readme_val).resolve()
    assert readme_path.parent == pyproject_dir.resolve(), f"readme must stay in mcp-server/: {readme_val}"
    assert readme_path.is_file(), f"readme file missing: {readme_path}"

    mcp_reqs = [Requirement(dep) for dep in dependencies if Requirement(dep).name.lower() == "mcp"]
    assert len(mcp_reqs) == 1, f"expected single mcp dependency, got {dependencies}"
    spec = mcp_reqs[0].specifier
    assert spec.contains(Version("1.0.0")), f"mcp specifier must allow 1.x: {mcp_reqs[0]}"
    assert not spec.contains(Version("2.0.0")), f"mcp specifier must reject 2.x: {mcp_reqs[0]}"
    assert any(
        s.operator == "<" and Version(s.version) <= Version("2")
        for s in spec
    ), f"mcp dependency must declare <2 upper bound: {mcp_reqs[0]}"
