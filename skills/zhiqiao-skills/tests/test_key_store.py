from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "skills/zhiqiao-skills/scripts"
KEY_STORE_PATH = SCRIPTS_DIR / "key_store.py"
CLI_PATH = SCRIPTS_DIR / "zhiqiao_api.py"
SETUP_KEY_PATH = REPO_ROOT / "setup_key.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import key_store  # noqa: E402
import zhiqiao_api as cli  # noqa: E402

setup_key = _load_module("setup_key_under_test", SETUP_KEY_PATH)

TEST_KEY_1 = "sk-test-" + "dpapi-roundtrip-0000"
TEST_KEY_2 = "sk-test-" + "env-override-9999"
TEST_KEY_OLD = "sk-test-" + "existing-valid-1111"
TEST_KEY_BAD_ONLINE = "sk-test-" + "invalid-online-2222"


class FakeResponse:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self.status = status
        self.headers: dict[str, str] = {}
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_: object) -> None:
        return None


@pytest.fixture(autouse=True)
def _isolate_env_and_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in (
        "ZHIQIAO_API_KEY",
        "ZHIQIAO_OPEN_API_KEY",
        "ZHIQIAO_BASE_URL",
        "ZHIQIAO_OPEN_BASE_URL",
        "ZHIQIAO_AUTH_SCHEME",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(key_store, "get_linux_fallback_path", lambda: tmp_path / ".config" / "zhiqiao-skills" / "api_key")


def test_validate_and_mask_api_key() -> None:
    assert key_store.validate_api_key(f"  {TEST_KEY_1}  ") == TEST_KEY_1
    assert key_store.mask_api_key(TEST_KEY_1) == "sk-****0000"
    assert key_store.mask_api_key("") == ""

    for bad in (
        "",
        "   ",
        "not-a-key",
        "sk-",
        "sk-test with space",
        "sk-test;rm -rf /",
        "sk-test\ndelete-generic-password",
        'sk-test"quote',
        "sk-test$(whoami)",
        "sk-test`id`",
    ):
        with pytest.raises(key_store.InvalidApiKeyError):
            key_store.validate_api_key(bad)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI real roundtrip only runs on Windows")
def test_windows_dpapi_real_roundtrip_and_no_plaintext(tmp_path: Path) -> None:
    saved = key_store.save_api_key(TEST_KEY_1, platform="win32")
    assert saved["backend"] == "windows_dpapi"
    assert saved["masked_key"] == "sk-****0000"
    assert TEST_KEY_1 not in json.dumps(saved, ensure_ascii=False)

    dpapi_path = key_store.get_windows_dpapi_path()
    assert dpapi_path == tmp_path / "localappdata" / "zhiqiao-skills" / "api_key.dpapi"
    assert dpapi_path.is_file()

    raw_bytes = dpapi_path.read_bytes()
    assert len(raw_bytes) > 0
    assert b"sk-test" not in raw_bytes
    assert b"dpapi-roundtrip" not in raw_bytes
    assert TEST_KEY_1.encode("utf-8") not in raw_bytes

    loaded, backend = key_store.load_api_key_with_backend(platform="win32")
    assert loaded == TEST_KEY_1
    assert backend == "windows_dpapi"

    assert key_store.delete_api_key(platform="win32") is True
    assert not dpapi_path.exists()
    assert key_store.delete_api_key(platform="win32") is False
    assert key_store.load_api_key(platform="win32") is None


def test_macos_security_stdin_no_argv_and_injection_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], str | None]] = []

    def fake_run(argv: list[str], *, input: str | None = None, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(argv), input))
        # 严禁在 argv 中暴露密钥明文
        for arg in argv:
            assert TEST_KEY_1 not in arg
        assert argv == ["/usr/bin/security", "-i"]
        if input and input.startswith("add-generic-password"):
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if input and input.startswith("find-generic-password"):
            return subprocess.CompletedProcess(argv, 0, stdout=f"{TEST_KEY_1}\n", stderr="")
        if input and input.startswith("delete-generic-password"):
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unknown")

    monkeypatch.setattr(key_store.subprocess, "run", fake_run)

    # 注入载荷必须在调用 subprocess 前被拦截
    with pytest.raises(key_store.InvalidApiKeyError):
        key_store.save_api_key("sk-test\nadd-generic-password -w evil", platform="darwin")
    assert calls == []

    saved = key_store.save_api_key(TEST_KEY_1, platform="darwin")
    assert saved["backend"] == "macos_keychain"
    assert calls[-1][0] == ["/usr/bin/security", "-i"]
    assert calls[-1][1] == f"add-generic-password -U -a zhiqiao -s zhiqiao-skills-api-key -w {TEST_KEY_1}\n"

    loaded, backend = key_store.load_api_key_with_backend(platform="darwin")
    assert loaded == TEST_KEY_1
    assert backend == "macos_keychain"

    assert key_store.delete_api_key(platform="darwin") is True


def test_linux_secret_tool_and_0600_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # 1) secret-tool 可用时通过 stdin 传参，零 argv 暴露
    st_calls: list[tuple[list[str], str | None]] = []

    def fake_run_ok(argv: list[str], *, input: str | None = None, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        st_calls.append((list(argv), input))
        for arg in argv:
            assert TEST_KEY_1 not in arg
        if "store" in argv:
            assert input == TEST_KEY_1
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if "lookup" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=TEST_KEY_1 + "\n", stderr="")
        if "clear" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")

    monkeypatch.setattr(key_store.shutil, "which", lambda cmd: "/usr/bin/secret-tool" if cmd == "secret-tool" else None)
    monkeypatch.setattr(key_store.subprocess, "run", fake_run_ok)

    saved = key_store.save_api_key(TEST_KEY_1, platform="linux")
    assert saved["backend"] == "linux_secret_service"
    assert saved["fallback"] is False
    loaded, backend = key_store.load_api_key_with_backend(platform="linux")
    assert loaded == TEST_KEY_1 and backend == "linux_secret_service"
    assert key_store.delete_api_key(platform="linux") is True

    # 2) 无桌面 secret-tool 时自动降级至 ~/.config/zhiqiao-skills/api_key（0600 权限 + 明确提示）
    monkeypatch.setattr(key_store.shutil, "which", lambda _cmd: None)
    saved_fb = key_store.save_api_key(TEST_KEY_1, platform="linux")
    assert saved_fb["backend"] == "linux_file_0600"
    assert saved_fb["fallback"] is True
    assert "0600" in saved_fb["notice"]

    fb_path = key_store.get_linux_fallback_path()
    assert fb_path.is_file()
    loaded_fb, backend_fb = key_store.load_api_key_with_backend(platform="linux")
    assert loaded_fb == TEST_KEY_1 and backend_fb == "linux_file_0600"

    assert key_store.delete_api_key(platform="linux") is True
    assert not fb_path.exists()


def test_env_priority_over_keystore(monkeypatch: pytest.MonkeyPatch) -> None:
    key_store.save_api_key(TEST_KEY_1)

    # 无环境变量时无感读本机加密保险箱
    val, src, _ = key_store.resolve_api_key_with_source()
    assert val == TEST_KEY_1
    assert src.startswith("keystore:")

    # 旧环境变量优先于保险箱
    monkeypatch.setenv("ZHIQIAO_OPEN_API_KEY", TEST_KEY_OLD)
    val2, src2, _ = key_store.resolve_api_key_with_source()
    assert val2 == TEST_KEY_OLD
    assert src2 == "env:ZHIQIAO_OPEN_API_KEY"

    # 新环境变量 ZHIQIAO_API_KEY 最高优先级
    monkeypatch.setenv("ZHIQIAO_API_KEY", TEST_KEY_2)
    val3, src3, _ = key_store.resolve_api_key_with_source()
    assert val3 == TEST_KEY_2
    assert src3 == "env:ZHIQIAO_API_KEY"


def test_cli_login_key_status_logout_never_leaks_plaintext() -> None:
    def ok_opener(req, timeout=None):
        assert req.full_url.endswith("/vip/open/balance")
        return FakeResponse({
            "code": 0,
            "data": {"remaining_quota": 500, "monthly_used": 10, "monthly_limit": 510, "plan_name": "专业版"},
        })

    # 1) login --cli 验证通过并保存
    code, out = cli.run_cli(["login", "--cli"], opener=ok_opener, prompt_fn=lambda _p: TEST_KEY_1)
    assert code == 0
    assert out["ok"] is True
    assert out["masked_key"] == "sk-****0000"
    assert "500" in out["status_summary"]
    assert "专业版" in out["status_summary"]
    assert TEST_KEY_1 not in json.dumps(out, ensure_ascii=False)

    # 2) key-status 仅输出脱敏掩码与存储后端，严禁吐明文
    code_s, out_s = cli.run_cli(["key-status"])
    assert code_s == 0
    assert out_s["configured"] is True
    assert out_s["masked_key"] == "sk-****0000"
    assert TEST_KEY_1 not in json.dumps(out_s, ensure_ascii=False)

    # 3) 无环境变量时普通命令无感使用本机加密保险箱中的 Key
    seen_headers: list[str | None] = []

    def bal_opener(req, timeout=None):
        seen_headers.append(req.get_header("X-api-key"))
        return FakeResponse({"code": 0, "data": {"remaining_quota": 500, "plan_name": "专业版"}})

    code_b, out_b = cli.run_cli(["balance"], opener=bal_opener)
    assert code_b == 0
    assert seen_headers == [TEST_KEY_1]

    # 4) logout 清理干净
    code_l, out_l = cli.run_cli(["logout"])
    assert code_l == 0
    assert out_l["removed"] is True
    assert key_store.load_api_key() is None


def test_setup_key_verification_failure_never_overwrites_existing_key() -> None:
    # 先存一个已有有效 Key
    key_store.save_api_key(TEST_KEY_OLD)

    def fail_opener(req, timeout=None):
        raise TimeoutError("network unreachable")

    with pytest.raises(setup_key.SetupKeyError) as exc:
        setup_key.save_and_verify_key(TEST_KEY_BAD_ONLINE, skip_verify=False, opener=fail_opener)
    assert TEST_KEY_BAD_ONLINE not in str(exc.value)
    # 已有有效 Key 必须毫发无损
    assert key_store.load_api_key() == TEST_KEY_OLD


def test_setup_key_headless_gui_falls_back_to_cli_and_verified_url() -> None:
    assert setup_key.OFFICIAL_API_KEYS_URL == "https://www.zhiqiaoai.com/developer/api-keys"
    assert setup_key.OFFICIAL_PROFILE_ENTRY == "开发者 / API Key"
    assert setup_key.OFFICIAL_RECOMMENDED_PRESET_LABEL == "Skill / MCP 推荐"
    assert setup_key.OFFICIAL_SELECT_ALL_LABEL == "一键全选"

    outputs: list[str] = []

    def ok_opener(req, timeout=None):
        return FakeResponse({"code": 0, "data": {"remaining_quota": 88, "plan_name": "体验版"}})

    # 模拟无 GUI 环境（gui_launcher 返回 False），自动无感降级到 CLI 模式
    rc = setup_key.main(
        [],
        opener=ok_opener,
        prompt_fn=lambda _p: TEST_KEY_1,
        gui_launcher=lambda **_: False,
        output_fn=outputs.append,
    )
    assert rc == 0
    assert key_store.load_api_key() == TEST_KEY_1
    joined = "\n".join(outputs)
    assert "sk-****0000" in joined
    assert "88" in joined
    assert TEST_KEY_1 not in joined
