#!/usr/bin/env python3
"""检查待发布文件中不应公开的网络地址、本机路径、内部仓名、合规违禁词和疑似凭据。"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
SKIP_PARTS = {".git", ".venv", "__pycache__", ".pytest_cache", "node_modules"}
FALLBACK_SKIP_FILES = {"HANDOFF.md", ".env"}
TEXT_SUFFIXES = {
    "",
    ".md",
    ".py",
    ".toml",
    ".yaml",
    ".yml",
    ".json",
    ".txt",
    ".sh",
    ".ts",
    ".env",
    ".example",
}

# 分段拼接避免扫描器对自身规则产生误报。
RULES = {
    "private IPv4": re.compile(
        r"(?<![\d.])(?:"
        + "10"
        + r"\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
        + "192"
        + r"\.168\.\d{1,3}\.\d{1,3}|"
        + "172"
        + r"\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![\d.])"
    ),
    "internal domain": re.compile("(?:" + "gitlab|" + "platform" + r")\.zhiqiaoai\.com", re.IGNORECASE),
    "deprecated gateway domain": re.compile("open" + r"\.zhiqiaocaijing\.com", re.IGNORECASE),
    "local absolute path": re.compile(
        r"(?:[Ee]:[/\\]" + "workcode" + r"|[Cc]:[/\\]" + "Users" + r")(?=$|[/\\])"
    ),
    "internal repo name": re.compile(
        r"(?<![A-Za-z0-9_])(?:"
        + "open" + "_platform|"
        + "zhiqiao" + "_agent|"
        + "quant" + "_api|"
        + "quant" + "_project|"
        + "account" + "_backend"
        + r")(?![A-Za-z0-9_])",
        re.IGNORECASE,
    ),
    "internal token name": re.compile("internal" + r"[_-]?token", re.IGNORECASE),
    "jwt token": re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    "compliance banned term": re.compile(
        "(?:"
        + "策略" + "市场|"
        + "因子" + "市场|"
        + "AI\\s*主观" + "选股|"
        + "连接" + "券商|"
        + "自动" + "交易|"
        + "保" + "本|"
        + "承诺" + "收益|"
        + "稳" + "赚|"
        + "必" + "涨|"
        + "无风险" + "收益|"
        + "百分百" + "盈利"
        + ")"
    ),
    "sk API key": re.compile(
        r"\bsk-(?!(?:zhiqiao-)?(?:replace[_-]?me|example|test|your[_-]|placeholder|dummy|fake|xxx|invalid))"
        r"(?:zhiqiao-)?[A-Za-z0-9_\-]{12,}\b",
        re.IGNORECASE,
    ),
    "credential assignment": re.compile(
        r"(?i)(?:api[_-]?key|secret|password|token)\s*[:=]\s*['\"]"
        r"(?!replace[-_]|<|your[-_]|example|test|invalid)[A-Za-z0-9_\-]{12,}"
    ),
}


def iter_publishable_files(root: Path = ROOT) -> Iterable[Path]:
    """优先按 git 跟踪及未忽略文件枚举，避免误扫 .venv/.git 与已忽略的本地 HANDOFF.md。"""
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            cwd=root,
            capture_output=True,
            check=True,
        )
        raw_items = proc.stdout.decode("utf-8", errors="ignore").split("\x00")
        for rel in raw_items:
            if not rel:
                continue
            path = root / rel
            if path.is_file() and not any(part in SKIP_PARTS for part in path.parts):
                yield path
        return
    except (OSError, subprocess.SubprocessError):
        pass

    for path in root.rglob("*"):
        if not path.is_file() or any(part in SKIP_PARTS for part in path.parts):
            continue
        if path.name in FALLBACK_SKIP_FILES:
            continue
        yield path


def scan_text(text: str, rel_path: str = "<memory>") -> list[str]:
    findings: list[str] = []
    for line_number, line in enumerate(text.splitlines(), 1):
        for label, rule in RULES.items():
            if rule.search(line):
                findings.append(f"{rel_path}:{line_number}: {label}")
    return findings


def scan(root: Path = ROOT) -> list[str]:
    findings: list[str] = []
    self_path = Path(__file__).resolve()
    for path in iter_publishable_files(root):
        if path.resolve() == self_path or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = path.relative_to(root).as_posix()
        findings.extend(scan_text(text, rel))
    return findings


def main() -> int:
    findings = scan()
    if findings:
        print("\n".join(findings))
        return 1
    print("Secret scan passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
