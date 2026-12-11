#!/usr/bin/env python3
"""智桥开放套件 API Key 跨平台加密配置工具（100% Python 3.10+ 标准库，零第三方依赖）。

默认启动 tkinter 图形小窗口；若当前为无桌面环境（SSH / 容器 / 无 tkinter）或传入 --cli，
自动无感降级为终端 getpass 掩码输入，绝不崩溃。

存储方式：
  - Windows：DPAPI (CryptProtectData) 加密落盘至 %LOCALAPPDATA%\\zhiqiao-skills\\api_key.dpapi
  - macOS：  Login Keychain（通过 /usr/bin/security -i 经 stdin 写入，零 argv 暴露）
  - Linux：  优先 Secret Service (secret-tool stdin)，无桌面 keyring 时降级至 ~/.config/zhiqiao-skills/api_key (0600)
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any, Callable

_SCRIPTS_DIR = Path(__file__).resolve().parent / "skills" / "zhiqiao-skills" / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import key_store  # noqa: E402
import zhiqiao_api  # noqa: E402

OFFICIAL_PORTAL_URL = "https://www.zhiqiaoai.com"
OFFICIAL_API_KEYS_URL = "https://www.zhiqiaoai.com/developer/api-keys"
OFFICIAL_PROFILE_ENTRY = "开发者 / API Key"
OFFICIAL_CREATE_BUTTON = "新建 API Key"
OFFICIAL_RECOMMENDED_PRESET_LABEL = "Skill / MCP 推荐"
OFFICIAL_SELECT_ALL_LABEL = "一键全选"


class SetupKeyError(RuntimeError):
    """配置或在线校验失败异常（消息已脱敏，严禁包含明文 API Key）。"""


def save_and_verify_key(
    api_key: str,
    *,
    skip_verify: bool = False,
    timeout: float = 15.0,
    opener: Callable[..., Any] = zhiqiao_api._NO_REDIRECT_OPENER,
    platform: str | None = None,
) -> dict[str, Any]:
    """校验格式 →（可选）免费调用 GET /vip/open/balance 验证 → 加密写入本机保险箱。

    在线校验失败或格式无效时立即抛 SetupKeyError，绝不覆盖本机已有有效 Key。
    """
    try:
        cleaned = key_store.validate_api_key(api_key)
    except key_store.InvalidApiKeyError as exc:
        raise SetupKeyError(str(exc)) from None

    balance_data: dict[str, Any] | None = None
    if not skip_verify:
        try:
            balance_data = zhiqiao_api.verify_api_key_balance(
                cleaned,
                timeout=timeout,
                opener=opener,
            )
        except zhiqiao_api.CliError as exc:
            msg = zhiqiao_api.redact_secrets(exc.message, cleaned)
            raise SetupKeyError(f"在线校验失败（{exc.category}）：{msg}。未覆盖本机已有有效密钥。") from None
        except Exception as exc:
            msg = zhiqiao_api.redact_secrets(str(exc), cleaned)
            raise SetupKeyError(f"在线校验异常（{type(exc).__name__}）：{msg}。未覆盖本机已有有效密钥。") from None

    try:
        saved = key_store.save_api_key(cleaned, platform=platform)
    except key_store.KeyStoreError as exc:
        raise SetupKeyError(zhiqiao_api.redact_secrets(str(exc), cleaned)) from None

    parts = [f"已加密保存（{saved['masked_key']}）至 {saved['backend_label']}"]
    if balance_data is not None:
        parts.append(zhiqiao_api.format_balance_brief(balance_data))
    else:
        parts.append("已跳过在线余额校验")
    summary = "；".join(parts) + "。"
    if saved.get("notice"):
        summary += f" {saved['notice']}"

    result: dict[str, Any] = {
        "ok": True,
        "verified": not skip_verify,
        "masked_key": saved["masked_key"],
        "backend": saved["backend"],
        "backend_label": saved["backend_label"],
        "fallback": saved["fallback"],
        "notice": saved["notice"],
        "summary": summary,
    }
    if balance_data is not None:
        result["balance"] = balance_data
    return result


def _format_status_line(status: dict[str, Any]) -> str:
    if not status.get("configured"):
        return f"当前状态：未配置（可用存储后端：{status.get('keystore_backend_label', '')}）"
    line = f"当前状态：已配置 {status['masked_key']}（来源：{status['source']}，后端：{status['backend_label']}）"
    if status.get("notice"):
        line += f"\n提示：{status['notice']}"
    return line


def run_cli_setup(
    *,
    skip_verify: bool = False,
    timeout: float = 15.0,
    opener: Callable[..., Any] = zhiqiao_api._NO_REDIRECT_OPENER,
    prompt_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] = print,
    platform: str | None = None,
) -> int:
    """无桌面环境或 --cli 模式下的终端掩码输入流程。"""
    output_fn("=== 智桥 API Key 加密配置工具（CLI 终端模式）===")
    output_fn(
        f"获取方式：访问 {OFFICIAL_API_KEYS_URL}（或登录 {OFFICIAL_PORTAL_URL} →「我的」→「{OFFICIAL_PROFILE_ENTRY}」→「{OFFICIAL_CREATE_BUTTON}」）"
    )
    output_fn(
        f"权限区可直接点击「{OFFICIAL_RECOMMENDED_PRESET_LABEL}」（一次配齐 8 个公开工具所需权限）或「{OFFICIAL_SELECT_ALL_LABEL}」；完整密钥仅显示一次，请复制后粘贴。"
    )
    output_fn(_format_status_line(key_store.get_key_status(platform=platform)))

    ask = prompt_fn or getpass.getpass
    try:
        raw_key = ask("请输入智桥 API Key（输入内容已隐藏，需以 sk- 开头）：")
    except (EOFError, KeyboardInterrupt):
        output_fn("已取消输入，未修改本机已保存的密钥。")
        return 1

    try:
        res = save_and_verify_key(
            raw_key or "",
            skip_verify=skip_verify,
            timeout=timeout,
            opener=opener,
            platform=platform,
        )
    except SetupKeyError as exc:
        output_fn(f"[失败] {exc}")
        return 1

    output_fn(f"[成功] {res['summary']}")
    return 0


def launch_gui(
    *,
    skip_verify: bool = False,
    timeout: float = 15.0,
    opener: Callable[..., Any] = zhiqiao_api._NO_REDIRECT_OPENER,
) -> bool:
    """启动 tkinter 跨平台加密配置窗口。若无 GUI 环境返回 False，由调用方自动降级至 CLI。"""
    try:
        import tkinter as tk
        from tkinter import ttk
    except Exception:
        return False

    try:
        root = tk.Tk()
    except Exception:
        return False

    root.title("智桥 API Key 加密配置工具")
    root.geometry("620x470")
    root.minsize(560, 430)

    container = ttk.Frame(root, padding=16)
    container.pack(fill="both", expand=True)

    # 1. 顶部官网获取引导区
    guide_frame = ttk.LabelFrame(container, text="第一步：获取智桥 API Key", padding=10)
    guide_frame.pack(fill="x", pady=(0, 10))

    guide_text = (
        f"1. 登录智桥官网 {OFFICIAL_PORTAL_URL}，进入「我的」→「{OFFICIAL_PROFILE_ENTRY}」→「{OFFICIAL_CREATE_BUTTON}」。\n"
        f"2. 创建弹窗权限区可直接点击「{OFFICIAL_RECOMMENDED_PRESET_LABEL}」或「{OFFICIAL_SELECT_ALL_LABEL}」，生成后完整密钥仅展示一次，请点击「复制」并粘贴至下方。\n"
        "3. 本工具仅调用系统原生加密保险箱保存，绝不明文落盘。"
    )
    ttk.Label(guide_frame, text=guide_text, justify="left", wraplength=560).pack(anchor="w")

    btn_row_top = ttk.Frame(guide_frame)
    btn_row_top.pack(fill="x", pady=(8, 0))
    ttk.Button(
        btn_row_top,
        text="去官网获取 API Key",
        command=lambda: webbrowser.open(OFFICIAL_API_KEYS_URL),
    ).pack(side="left")
    ttk.Label(btn_row_top, text=f"  {OFFICIAL_API_KEYS_URL}", foreground="#4b5563").pack(side="left")

    # 2. 当前存储状态区（仅显示脱敏掩码）
    status_var = tk.StringVar(value=_format_status_line(key_store.get_key_status()))
    status_label = ttk.Label(container, textvariable=status_var, justify="left", wraplength=570, foreground="#1f2937")
    status_label.pack(fill="x", pady=(0, 10))

    # 3. 密钥输入区
    input_frame = ttk.LabelFrame(container, text="第二步：粘贴并加密保存 API Key", padding=10)
    input_frame.pack(fill="x", pady=(0, 10))

    key_var = tk.StringVar()
    show_plain = tk.BooleanVar(value=False)
    skip_var = tk.BooleanVar(value=skip_verify)

    entry_row = ttk.Frame(input_frame)
    entry_row.pack(fill="x")

    key_entry = ttk.Entry(entry_row, textvariable=key_var, show="•")
    key_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

    def _toggle_visibility() -> None:
        if show_plain.get():
            show_plain.set(False)
            key_entry.configure(show="•")
            toggle_btn.configure(text="显示")
        else:
            show_plain.set(True)
            key_entry.configure(show="")
            toggle_btn.configure(text="隐藏")

    def _paste_clipboard() -> None:
        try:
            clip = root.clipboard_get()
        except Exception:
            _set_feedback("剪贴板为空或无法读取，请使用 Ctrl+V / Cmd+V 手动粘贴。", "#b91c1c")
            return
        key_var.set(str(clip).strip())
        _set_feedback("已从剪贴板填入，请点击「加密保存并验证余额」。", "#374151")

    ttk.Button(entry_row, text="从剪贴板粘贴", command=_paste_clipboard).pack(side="left", padx=(0, 4))
    toggle_btn = ttk.Button(entry_row, text="显示", width=6, command=_toggle_visibility)
    toggle_btn.pack(side="left")

    ttk.Checkbutton(
        input_frame,
        text="跳过在线校验（仅校验 sk- 格式后直接加密保存，离线环境可用）",
        variable=skip_var,
    ).pack(anchor="w", pady=(8, 0))

    # 4. 反馈信息区
    feedback_var = tk.StringVar(value="提示：未勾选跳过在线校验时，将免费调用余额接口验证通过后再写入保险箱，失败绝不覆盖已有有效 Key。")
    feedback_label = tk.Label(
        container,
        textvariable=feedback_var,
        justify="left",
        anchor="w",
        wraplength=570,
        fg="#374151",
    )
    feedback_label.pack(fill="x", pady=(4, 10))

    def _set_feedback(text: str, color: str) -> None:
        feedback_var.set(text)
        feedback_label.configure(fg=color)

    def _refresh_status() -> None:
        status_var.set(_format_status_line(key_store.get_key_status()))

    # 5. 操作按钮区
    action_row = ttk.Frame(container)
    action_row.pack(fill="x")

    def _on_save() -> None:
        raw_val = key_var.get()
        do_skip = bool(skip_var.get())
        save_btn.configure(state="disabled")
        clear_btn.configure(state="disabled")
        _set_feedback("正在校验并加密保存，请稍候...", "#1d4ed8")

        def _worker() -> None:
            try:
                res = save_and_verify_key(
                    raw_val,
                    skip_verify=do_skip,
                    timeout=timeout,
                    opener=opener,
                )
            except SetupKeyError as exc:
                err_msg = str(exc)

                def _fail() -> None:
                    save_btn.configure(state="normal")
                    clear_btn.configure(state="normal")
                    _set_feedback(err_msg, "#b91c1c")

                root.after(0, _fail)
                return

            def _ok() -> None:
                save_btn.configure(state="normal")
                clear_btn.configure(state="normal")
                key_var.set("")
                _refresh_status()
                bal = res.get("balance")
                if isinstance(bal, dict):
                    rem = bal.get("remaining_quota") if bal.get("remaining_quota") is not None else bal.get("quota")
                    plan = str(bal.get("plan_name") or "未返回")
                    detail = f"验证通过并已加密保存（{res['masked_key']}）！\n当前可用算力：{rem}    会员等级：{plan}\n存储后端：{res['backend_label']}"
                    if res.get("notice"):
                        detail += f"\n注意：{res['notice']}"
                else:
                    detail = f"已加密保存（{res['masked_key']}）至 {res['backend_label']}（已跳过在线校验）。"
                    if res.get("notice"):
                        detail += f"\n注意：{res['notice']}"
                _set_feedback(detail, "#15803d")

            root.after(0, _ok)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_clear() -> None:
        try:
            removed = key_store.delete_api_key()
        except key_store.KeyStoreError as exc:
            _set_feedback(f"清除失败：{exc}", "#b91c1c")
            return
        _refresh_status()
        if removed:
            _set_feedback("已清除本机加密保险箱中保存的 API Key。", "#15803d")
        else:
            _set_feedback("本机加密保险箱中未发现已保存的 API Key。", "#374151")

    save_btn = ttk.Button(action_row, text="加密保存并验证余额", command=_on_save)
    save_btn.pack(side="left", padx=(0, 8))
    clear_btn = ttk.Button(action_row, text="清除已存密钥", command=_on_clear)
    clear_btn.pack(side="left")
    ttk.Button(action_row, text="关闭", command=root.destroy).pack(side="right")

    key_entry.focus_set()
    root.mainloop()
    return True


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="setup_key.py",
        description="智桥 API Key 跨平台原生加密配置小工具（默认拉起图形窗口，无桌面环境自动降级为 CLI 掩码输入）。",
    )
    parser.add_argument("--cli", action="store_true", help="强制使用终端 getpass 掩码输入模式")
    parser.add_argument("--skip-verify", action="store_true", help="跳过在线余额校验，仅校验格式后直接加密保存")
    parser.add_argument("--logout", "--clear", dest="logout", action="store_true", help="清除本机加密保险箱中的 API Key")
    parser.add_argument("--status", action="store_true", help="查看当前密钥状态（仅输出脱敏掩码与存储后端）")
    parser.add_argument("--timeout", type=float, default=15.0, help="在线校验超时秒数（默认 15s）")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    opener: Callable[..., Any] = zhiqiao_api._NO_REDIRECT_OPENER,
    prompt_fn: Callable[[str], str] | None = None,
    gui_launcher: Callable[..., bool] | None = None,
    output_fn: Callable[[str], None] = print,
    platform: str | None = None,
) -> int:
    zhiqiao_api.configure_utf8_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.status:
        status = key_store.get_key_status(platform=platform)
        output_fn(json.dumps(status, ensure_ascii=False, indent=2))
        return 0

    if args.logout:
        try:
            removed = key_store.delete_api_key(platform=platform)
        except key_store.KeyStoreError as exc:
            output_fn(f"[失败] {exc}")
            return 1
        output_fn("已清除本机加密保险箱中的 API Key。" if removed else "本机加密保险箱中未发现已保存的 API Key。")
        return 0

    if not args.cli:
        launcher = gui_launcher or launch_gui
        if launcher(skip_verify=args.skip_verify, timeout=args.timeout, opener=opener):
            return 0
        output_fn("未检测到可用图形界面环境，已自动切换为终端掩码输入模式。")

    return run_cli_setup(
        skip_verify=args.skip_verify,
        timeout=args.timeout,
        opener=opener,
        prompt_fn=prompt_fn,
        output_fn=output_fn,
        platform=platform,
    )


if __name__ == "__main__":
    sys.exit(main())
