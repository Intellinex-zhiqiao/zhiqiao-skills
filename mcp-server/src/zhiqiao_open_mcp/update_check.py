"""轻量非阻塞版本更新检测（24h 节流、1.5s 超时、国内优先、永不静默覆写本地代码）。"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

UPDATE_CHECK_TTL_SECONDS = 86400.0
UPDATE_CHECK_TIMEOUT_SECONDS = 1.5
DOMESTIC_LLMS_URL = "https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/llms.txt"
GITHUB_LLMS_URL = "https://raw.githubusercontent.com/Intellinex-zhiqiao/zhiqiao-skills/main/llms.txt"
UPDATE_CHECK_URLS: tuple[str, ...] = (DOMESTIC_LLMS_URL, GITHUB_LLMS_URL)
DISABLE_UPDATE_CHECK_ENV = "ZHIQIAO_DISABLE_UPDATE_CHECK"
ZIP_DOWNLOAD_URL = "https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/zhiqiao-skills.zip"

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_KIT_VERSION_RE = re.compile(r"(?im)^\s*Kit-Version\s*:\s*v?(\d+\.\d+\.\d+)\s*$")
_MAX_READ_BYTES = 65536
_NOTIFIED_VERSIONS: set[str] = set()


def _default_current_version() -> str:
    try:
        from . import __version__

        return str(__version__)
    except Exception:
        return "0.2.0"


def default_cache_path() -> Path:
    return Path.home() / ".zhiqiao" / "update_check.json"


def is_update_check_disabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    raw = str(source.get(DISABLE_UPDATE_CHECK_ENV, "") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def parse_semver(version: str | None) -> tuple[int, int, int] | None:
    if not isinstance(version, str):
        return None
    m = _SEMVER_RE.fullmatch(version.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def is_newer_version(remote: str | None, local: str | None) -> bool:
    r = parse_semver(remote)
    l = parse_semver(local)
    return bool(r is not None and l is not None and r > l)


def parse_kit_version(text: str) -> str | None:
    if not isinstance(text, str) or not text:
        return None
    m = _KIT_VERSION_RE.search(text)
    return m.group(1) if m else None


def build_update_notice(local_version: str, remote_version: str) -> str:
    return (
        f"检测到智桥开放套件（Zhiqiao Open Kit）新版本 v{remote_version}（当前 v{local_version}）。"
        "请先提醒用户并征得同意后再升级：git 仓库可执行 `git pull && pip install -U ./mcp-server`，"
        f"或重新下载国内免翻墙压缩包 {ZIP_DOWNLOAD_URL} "
        f"（如需关闭更新提醒，可设置 {DISABLE_UPDATE_CHECK_ENV}=1）。"
    )


def _read_cache(cache_path: Path) -> dict[str, Any] | None:
    try:
        raw = cache_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_cache(cache_path: Path, checked_at: float, latest_version: str | None) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"checked_at": checked_at, "latest_version": latest_version},
            ensure_ascii=False,
        )
        cache_path.write_text(payload, encoding="utf-8")
    except Exception:
        pass


def _fetch_remote_version(
    urls: tuple[str, ...],
    timeout_seconds: float,
    opener: Callable[..., Any],
    user_agent: str,
) -> str | None:
    for url in urls:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": user_agent, "Accept": "text/plain, */*"},
                method="GET",
            )
            with opener(req, timeout=timeout_seconds) as resp:
                try:
                    raw = resp.read(_MAX_READ_BYTES)
                except TypeError:
                    raw = resp.read()
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            ver = parse_kit_version(text)
            if ver is not None:
                return ver
        except Exception:
            continue
    return None


def check_for_update_version(
    *,
    current_version: str | None = None,
    cache_path: Path | None = None,
    ttl_seconds: float = UPDATE_CHECK_TTL_SECONDS,
    timeout_seconds: float = UPDATE_CHECK_TIMEOUT_SECONDS,
    urls: tuple[str, ...] = UPDATE_CHECK_URLS,
    now_fn: Callable[[], float] = time.time,
    opener: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """返回 `(remote_version, notice)`；无更新、禁用或异常均静默返回 `(None, None)`。"""
    try:
        if is_update_check_disabled(env):
            return None, None

        local_ver = current_version or _default_current_version()
        now = float(now_fn())
        path = cache_path if cache_path is not None else default_cache_path()

        cached = _read_cache(path)
        if cached is not None:
            checked_at = cached.get("checked_at")
            if isinstance(checked_at, (int, float)) and not isinstance(checked_at, bool):
                age = now - float(checked_at)
                if 0 <= age < ttl_seconds:
                    latest = cached.get("latest_version")
                    if isinstance(latest, str) and is_newer_version(latest, local_ver):
                        return latest, build_update_notice(local_ver, latest)
                    return None, None

        active_opener = urllib.request.urlopen if opener is None else opener
        latest = _fetch_remote_version(
            urls=urls,
            timeout_seconds=timeout_seconds,
            opener=active_opener,
            user_agent=f"zhiqiao-open-mcp/{local_ver}",
        )
        _write_cache(path, now, latest)
        if latest is not None and is_newer_version(latest, local_ver):
            return latest, build_update_notice(local_ver, latest)
        return None, None
    except Exception:
        return None, None


def check_for_update(**kwargs: Any) -> str | None:
    """检查是否有更新，返回简洁提醒文案或 None（永不抛异常）。"""
    _, notice = check_for_update_version(**kwargs)
    return notice


def reset_notified_state() -> None:
    """清空进程内已提醒版本记录（仅用于单元测试）。"""
    _NOTIFIED_VERSIONS.clear()


def get_update_notice_once(**kwargs: Any) -> str | None:
    """进程内去重：每个新版本仅返回 1 次提醒文案，后续调用返回 None 防刷屏。"""
    remote_ver, notice = check_for_update_version(**kwargs)
    if not remote_ver or not notice:
        return None
    if remote_ver in _NOTIFIED_VERSIONS:
        return None
    _NOTIFIED_VERSIONS.add(remote_ver)
    return notice
