#!/usr/bin/env python3
"""智桥开放套件跨平台原生加密密钥存储（100% Python 3.10+ 标准库，零第三方依赖）。

存储后端（按操作系统自动选择）：
  - Windows：ctypes 调用 Crypt32.dll (DPAPI CryptProtectData / CryptUnprotectData)
             + Kernel32.dll (LocalFree)，密文落盘至 %LOCALAPPDATA%\\zhiqiao-skills\\api_key.dpapi。
  - macOS：  通过 /usr/bin/security -i 经 stdin 读写 Login Keychain（绝不在 argv 暴露密钥）。
  - Linux：  优先调用 secret-tool（stdin 传参接入 GNOME Keyring / libsecret）；
             无桌面 keyring 或不可用时自动降级至 ~/.config/zhiqiao-skills/api_key（目录 0700、文件 0600）。

统一读取优先级：
  1) 环境变量 ZHIQIAO_API_KEY
  2) 兼容旧环境变量 ZHIQIAO_OPEN_API_KEY
  3) 本机系统加密保险箱
"""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SERVICE_NAME = "zhiqiao-skills-api-key"
ACCOUNT_NAME = "zhiqiao"
APP_DIR_NAME = "zhiqiao-skills"
WIN_DPAPI_FILENAME = "api_key.dpapi"
LINUX_FALLBACK_FILENAME = "api_key"

API_KEY_PREFIX = "sk-"
_API_KEY_STRICT_RE = re.compile(r"^sk-[A-Za-z0-9._-]+$")
_CRYPTPROTECT_UI_FORBIDDEN = 0x01

BACKEND_LABELS: dict[str, str] = {
    "windows_dpapi": "Windows DPAPI 原生加密保险箱",
    "macos_keychain": "macOS Login Keychain 钥匙串",
    "linux_secret_service": "Linux Secret Service (secret-tool)",
    "linux_file_0600": "Linux 0600 权限文件（桌面 keyring 不可用降级）",
    "env": "环境变量",
}


class KeyStoreError(RuntimeError):
    """密钥存储或校验异常（异常消息严禁包含明文 API Key）。"""


class InvalidApiKeyError(KeyStoreError, ValueError):
    """API Key 格式不符合规范（必须以 sk- 开头且仅含 [A-Za-z0-9._-]）。"""


def validate_api_key(api_key: str) -> str:
    """写前/读后强校验：必须以 sk- 开头且严格匹配 ^[A-Za-z0-9._-]+$，防命令注入与控制字符。"""
    if not isinstance(api_key, str):
        raise InvalidApiKeyError("API Key 必须为字符串。")
    cleaned = api_key.strip()
    if not cleaned:
        raise InvalidApiKeyError("API Key 不能为空。")
    if not cleaned.startswith(API_KEY_PREFIX):
        raise InvalidApiKeyError("API Key 格式无效：必须以 sk- 开头。")
    if not _API_KEY_STRICT_RE.fullmatch(cleaned):
        raise InvalidApiKeyError(
            "API Key 包含非法字符：仅允许以 sk- 开头且全部由字母、数字、点(.)、下划线(_)和短横线(-)组成。"
        )
    return cleaned


def mask_api_key(api_key: str | None) -> str:
    """将 API Key 脱敏为 sk-****xxxx 形态，严禁回显完整明文。"""
    if not api_key:
        return ""
    cleaned = api_key.strip()
    if not cleaned:
        return ""
    if cleaned.startswith(API_KEY_PREFIX):
        suffix = cleaned[-4:] if len(cleaned) > len(API_KEY_PREFIX) + 4 else ""
        return f"sk-****{suffix}"
    suffix = cleaned[-4:] if len(cleaned) > 4 else ""
    return f"****{suffix}"


def missing_api_key_guidance() -> str:
    """当环境变量与本机加密保险箱均未配置 API Key 时的清晰中文引导。"""
    return (
        "未检测到 API Key（已检查环境变量 ZHIQIAO_API_KEY / ZHIQIAO_OPEN_API_KEY 与本机加密保险箱）。"
        "请运行 `python3 setup_key.py` 弹出窗口加密保存，或执行 "
        "`python3 skills/zhiqiao-skills/scripts/zhiqiao_api.py login`（无桌面环境可加 --cli），"
        "也可显式设置环境变量 ZHIQIAO_API_KEY。"
    )


def get_windows_dpapi_path() -> Path:
    """返回 Windows DPAPI 密文文件路径：%LOCALAPPDATA%\\zhiqiao-skills\\api_key.dpapi。"""
    local_app_data = (os.getenv("LOCALAPPDATA") or "").strip()
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    return base / APP_DIR_NAME / WIN_DPAPI_FILENAME


def get_linux_fallback_path() -> Path:
    """返回 Linux 无桌面 keyring 时的 0600 降级文件路径：~/.config/zhiqiao-skills/api_key。"""
    return Path.home() / ".config" / APP_DIR_NAME / LINUX_FALLBACK_FILENAME


def _atomic_write_bytes(target: Path, data: bytes, *, posix_file_mode: int | None = None, posix_dir_mode: int | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if posix_dir_mode is not None and os.name != "nt":
        try:
            os.chmod(target.parent, posix_dir_mode)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        if posix_file_mode is not None and os.name != "nt":
            try:
                os.fchmod(fd, posix_file_mode)
            except (AttributeError, OSError):
                os.chmod(tmp_name, posix_file_mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
        os.replace(tmp_name, target)
        if posix_file_mode is not None and os.name != "nt":
            try:
                os.chmod(target, posix_file_mode)
            except OSError:
                pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Windows DPAPI backend (ctypes -> Crypt32.dll + Kernel32.dll)
# ---------------------------------------------------------------------------

def _get_win32_dpapi_bindings() -> tuple[type[ctypes.Structure], Any, Any, Any]:
    """为 64 位 Windows 显式声明 DATA_BLOB 与 CryptProtectData / CryptUnprotectData / LocalFree 类型签名。"""
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.c_void_p),
        ]

    crypt32 = ctypes.WinDLL("Crypt32.dll", use_last_error=True)
    kernel32 = ctypes.WinDLL("Kernel32.dll", use_last_error=True)

    p_blob = ctypes.POINTER(DATA_BLOB)

    crypt_protect = crypt32.CryptProtectData
    crypt_protect.argtypes = [
        p_blob,            # pDataIn
        ctypes.c_wchar_p,  # szDataDescr
        p_blob,            # pOptionalEntropy
        ctypes.c_void_p,   # pvReserved
        ctypes.c_void_p,   # pPromptStruct
        wintypes.DWORD,    # dwFlags
        p_blob,            # pDataOut
    ]
    crypt_protect.restype = wintypes.BOOL

    crypt_unprotect = crypt32.CryptUnprotectData
    crypt_unprotect.argtypes = [
        p_blob,                           # pDataIn
        ctypes.POINTER(ctypes.c_void_p),  # ppszDataDescr
        p_blob,                           # pOptionalEntropy
        ctypes.c_void_p,                  # pvReserved
        ctypes.c_void_p,                  # pPromptStruct
        wintypes.DWORD,                   # dwFlags
        p_blob,                           # pDataOut
    ]
    crypt_unprotect.restype = wintypes.BOOL

    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    return DATA_BLOB, crypt_protect, crypt_unprotect, local_free


def _win_dpapi_encrypt(plaintext: bytes) -> bytes:
    DATA_BLOB, crypt_protect, _, local_free = _get_win32_dpapi_bindings()
    buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = DATA_BLOB(len(plaintext), ctypes.cast(buf, ctypes.c_void_p))
    out_blob = DATA_BLOB()
    try:
        ok = crypt_protect(
            ctypes.byref(in_blob),
            SERVICE_NAME,
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok or not out_blob.pbData:
            err_code = ctypes.get_last_error()
            raise KeyStoreError(f"Windows DPAPI 加密失败（错误码 {err_code}）。")
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            local_free(out_blob.pbData)


def _win_dpapi_decrypt(ciphertext: bytes) -> bytes:
    if not ciphertext:
        raise KeyStoreError("Windows DPAPI 密文为空。")
    DATA_BLOB, _, crypt_unprotect, local_free = _get_win32_dpapi_bindings()
    buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = DATA_BLOB(len(ciphertext), ctypes.cast(buf, ctypes.c_void_p))
    out_blob = DATA_BLOB()
    try:
        ok = crypt_unprotect(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok or not out_blob.pbData:
            err_code = ctypes.get_last_error()
            raise KeyStoreError(f"Windows DPAPI 解密失败（错误码 {err_code}）。")
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            local_free(out_blob.pbData)


def _win_save(api_key: str) -> dict[str, Any]:
    path = get_windows_dpapi_path()
    ciphertext = _win_dpapi_encrypt(api_key.encode("utf-8"))
    _atomic_write_bytes(path, ciphertext)
    return {
        "backend": "windows_dpapi",
        "backend_label": BACKEND_LABELS["windows_dpapi"],
        "storage_location": str(path),
        "fallback": False,
        "notice": "",
    }


def _win_load() -> tuple[str | None, str]:
    path = get_windows_dpapi_path()
    if not path.is_file():
        return None, "windows_dpapi"
    ciphertext = path.read_bytes()
    if not ciphertext:
        return None, "windows_dpapi"
    plaintext = _win_dpapi_decrypt(ciphertext).decode("utf-8", errors="strict").strip()
    return (plaintext or None), "windows_dpapi"


def _win_delete() -> bool:
    path = get_windows_dpapi_path()
    if path.exists():
        path.unlink()
        return True
    return False


# ---------------------------------------------------------------------------
# macOS Login Keychain backend (/usr/bin/security -i via stdin)
# ---------------------------------------------------------------------------

def _run_macos_security(stdin_command: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["/usr/bin/security", "-i"],
            input=stdin_command,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except OSError as exc:
        raise KeyStoreError(f"调用 macOS Keychain (/usr/bin/security) 失败：{type(exc).__name__}") from None
    except subprocess.TimeoutExpired:
        raise KeyStoreError("调用 macOS Keychain (/usr/bin/security) 超时。") from None


def _macos_save(api_key: str) -> dict[str, Any]:
    # api_key 已通过 validate_api_key 严格白名单校验（仅 ^[A-Za-z0-9._-]+$），安全经 stdin 传入。
    cmd = f"add-generic-password -U -a {ACCOUNT_NAME} -s {SERVICE_NAME} -w {api_key}\n"
    proc = _run_macos_security(cmd)
    stderr_lower = (proc.stderr or "").lower()
    if proc.returncode != 0 or "security:" in stderr_lower or "error" in stderr_lower:
        raise KeyStoreError("写入 macOS Login Keychain 失败，请检查钥匙串权限是否已解锁。")
    return {
        "backend": "macos_keychain",
        "backend_label": BACKEND_LABELS["macos_keychain"],
        "storage_location": f"macOS Keychain ({SERVICE_NAME})",
        "fallback": False,
        "notice": "",
    }


def _macos_load() -> tuple[str | None, str]:
    cmd = f"find-generic-password -a {ACCOUNT_NAME} -s {SERVICE_NAME} -w\n"
    proc = _run_macos_security(cmd)
    stderr_lower = (proc.stderr or "").lower()
    out = (proc.stdout or "").strip()
    if "could not be found" in stderr_lower or not out:
        return None, "macos_keychain"
    if proc.returncode != 0:
        return None, "macos_keychain"
    return out, "macos_keychain"


def _macos_delete() -> bool:
    cmd = f"delete-generic-password -a {ACCOUNT_NAME} -s {SERVICE_NAME}\n"
    proc = _run_macos_security(cmd)
    stderr_lower = (proc.stderr or "").lower()
    if "could not be found" in stderr_lower:
        return False
    if proc.returncode != 0 or "security:" in stderr_lower:
        raise KeyStoreError("删除 macOS Login Keychain 密钥失败。")
    return True


# ---------------------------------------------------------------------------
# Linux backend (secret-tool primary, ~/.config/zhiqiao-skills/api_key 0600 fallback)
# ---------------------------------------------------------------------------

def _find_secret_tool() -> str | None:
    return shutil.which("secret-tool")


def _linux_save(api_key: str) -> dict[str, Any]:
    secret_tool = _find_secret_tool()
    if secret_tool:
        try:
            proc = subprocess.run(
                [
                    secret_tool,
                    "store",
                    "--label=Zhiqiao API Key",
                    "service",
                    SERVICE_NAME,
                    "account",
                    ACCOUNT_NAME,
                ],
                input=api_key,
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                # 清理历史降级文件，避免残留
                fb = get_linux_fallback_path()
                if fb.exists():
                    try:
                        fb.unlink()
                    except OSError:
                        pass
                return {
                    "backend": "linux_secret_service",
                    "backend_label": BACKEND_LABELS["linux_secret_service"],
                    "storage_location": f"Secret Service ({SERVICE_NAME})",
                    "fallback": False,
                    "notice": "",
                }
        except (OSError, subprocess.TimeoutExpired):
            pass

    # 无桌面 keyring 或不可用：降级至 ~/.config/zhiqiao-skills/api_key（目录 0700、文件 0600）
    fb_path = get_linux_fallback_path()
    _atomic_write_bytes(
        fb_path,
        (api_key + "\n").encode("utf-8"),
        posix_file_mode=0o600,
        posix_dir_mode=0o700,
    )
    return {
        "backend": "linux_file_0600",
        "backend_label": BACKEND_LABELS["linux_file_0600"],
        "storage_location": str(fb_path),
        "fallback": True,
        "notice": (
            "未检测到可用的桌面 Secret Service (secret-tool)，"
            f"已降级保存至权限受限文件 {fb_path}（目录 0700、文件 0600，仅当前用户可读）。"
        ),
    }


def _linux_load() -> tuple[str | None, str]:
    secret_tool = _find_secret_tool()
    if secret_tool:
        try:
            proc = subprocess.run(
                [secret_tool, "lookup", "service", SERVICE_NAME, "account", ACCOUNT_NAME],
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and (proc.stdout or "").strip():
                return proc.stdout.strip(), "linux_secret_service"
        except (OSError, subprocess.TimeoutExpired):
            pass

    fb_path = get_linux_fallback_path()
    if fb_path.is_file():
        raw = fb_path.read_text(encoding="utf-8", errors="strict").strip()
        if raw:
            return raw, "linux_file_0600"

    default_backend = "linux_secret_service" if secret_tool else "linux_file_0600"
    return None, default_backend


def _linux_delete() -> bool:
    removed = False
    secret_tool = _find_secret_tool()
    if secret_tool:
        try:
            lookup = subprocess.run(
                [secret_tool, "lookup", "service", SERVICE_NAME, "account", ACCOUNT_NAME],
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
            had_secret = lookup.returncode == 0 and bool((lookup.stdout or "").strip())
            proc = subprocess.run(
                [secret_tool, "clear", "service", SERVICE_NAME, "account", ACCOUNT_NAME],
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and had_secret:
                removed = True
        except (OSError, subprocess.TimeoutExpired):
            pass

    fb_path = get_linux_fallback_path()
    if fb_path.exists():
        fb_path.unlink()
        removed = True
    return removed


# ---------------------------------------------------------------------------
# Unified public API
# ---------------------------------------------------------------------------

def detect_platform_backend(platform: str | None = None) -> str:
    plat = (platform or sys.platform).lower()
    if plat.startswith("win"):
        return "windows_dpapi"
    if plat == "darwin":
        return "macos_keychain"
    return "linux_secret_service" if _find_secret_tool() else "linux_file_0600"


def save_api_key(api_key: str, *, platform: str | None = None) -> dict[str, Any]:
    """校验并加密保存 API Key 至当前操作系统的原生保险箱。"""
    cleaned = validate_api_key(api_key)
    plat = (platform or sys.platform).lower()
    if plat.startswith("win"):
        meta = _win_save(cleaned)
    elif plat == "darwin":
        meta = _macos_save(cleaned)
    else:
        meta = _linux_save(cleaned)
    return {**meta, "masked_key": mask_api_key(cleaned)}


def load_api_key_with_backend(*, platform: str | None = None) -> tuple[str | None, str]:
    """从当前操作系统原生保险箱读取 API Key，返回 (api_key_or_none, backend_id)。"""
    plat = (platform or sys.platform).lower()
    if plat.startswith("win"):
        raw, backend = _win_load()
    elif plat == "darwin":
        raw, backend = _macos_load()
    else:
        raw, backend = _linux_load()
    if not raw:
        return None, backend
    return validate_api_key(raw), backend


def load_api_key(*, platform: str | None = None) -> str | None:
    """仅从本机加密保险箱读取 API Key（不读环境变量）。"""
    key, _ = load_api_key_with_backend(platform=platform)
    return key


def delete_api_key(*, platform: str | None = None) -> bool:
    """清除本机加密保险箱中保存的 API Key。返回是否实际清除了已有密钥。"""
    plat = (platform or sys.platform).lower()
    if plat.startswith("win"):
        return _win_delete()
    if plat == "darwin":
        return _macos_delete()
    return _linux_delete()


def resolve_api_key_with_source(*, platform: str | None = None) -> tuple[str | None, str, str]:
    """统一无感读取：环境变量 ZHIQIAO_API_KEY > ZHIQIAO_OPEN_API_KEY > 本机加密保险箱。

    返回 (api_key_or_none, source, backend)。
    """
    primary = (os.getenv("ZHIQIAO_API_KEY") or "").strip()
    if primary:
        return primary, "env:ZHIQIAO_API_KEY", "env"
    legacy = (os.getenv("ZHIQIAO_OPEN_API_KEY") or "").strip()
    if legacy:
        return legacy, "env:ZHIQIAO_OPEN_API_KEY", "env"
    try:
        stored, backend = load_api_key_with_backend(platform=platform)
    except KeyStoreError:
        stored, backend = None, detect_platform_backend(platform=platform)
    if stored:
        return stored, f"keystore:{backend}", backend
    return None, "none", backend


def resolve_api_key(*, platform: str | None = None) -> str | None:
    """统一无感读取 API Key，未找到返回 None。"""
    key, _, _ = resolve_api_key_with_source(platform=platform)
    return key


def get_key_status(*, platform: str | None = None) -> dict[str, Any]:
    """返回安全的密钥状态（仅含脱敏掩码、来源与存储后端，严禁包含任何明文）。"""
    plat = (platform or sys.platform).lower()
    env_primary = (os.getenv("ZHIQIAO_API_KEY") or "").strip()
    env_legacy = (os.getenv("ZHIQIAO_OPEN_API_KEY") or "").strip()

    stored_key: str | None = None
    stored_backend = detect_platform_backend(platform=plat)
    keystore_error = ""
    try:
        stored_key, stored_backend = load_api_key_with_backend(platform=plat)
    except KeyStoreError as exc:
        keystore_error = str(exc)

    if env_primary:
        active_key: str | None = env_primary
        source = "env:ZHIQIAO_API_KEY"
        backend = "env"
    elif env_legacy:
        active_key = env_legacy
        source = "env:ZHIQIAO_OPEN_API_KEY"
        backend = "env"
    elif stored_key:
        active_key = stored_key
        source = f"keystore:{stored_backend}"
        backend = stored_backend
    else:
        active_key = None
        source = "none"
        backend = stored_backend

    notice = ""
    if stored_backend == "linux_file_0600" and stored_key:
        notice = "当前使用 Linux 0600 权限文件降级存储（桌面 Secret Service 不可用）。"
    elif keystore_error:
        notice = keystore_error

    return {
        "configured": bool(active_key),
        "source": source,
        "backend": backend,
        "backend_label": BACKEND_LABELS.get(backend, backend),
        "masked_key": mask_api_key(active_key),
        "env_override": bool(env_primary or env_legacy),
        "stored_in_keystore": bool(stored_key),
        "keystore_backend": stored_backend,
        "keystore_backend_label": BACKEND_LABELS.get(stored_backend, stored_backend),
        "notice": notice,
    }
