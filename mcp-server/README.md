# zhiqiao-open-mcp

智桥开放平台（`https://api.zhiqiaocaijing.com`）原生 MCP Server，提供 17 个已上线公网工具（2 个主入口 + 15 个进阶工具），覆盖 A 股行情、财务估值、因子目录、结构化明细导出、策略与回测历史读取、因子 IC/IR 检验及智桥金融投研智能体分身。

- 完整文档与接入指南：见仓库根目录 `README.md`（[GitHub 主文档](https://github.com/Intellinex-zhiqiao/zhiqiao-skills/blob/main/README.md)）
- 公开仓库主页：[https://github.com/Intellinex-zhiqiao/zhiqiao-skills](https://github.com/Intellinex-zhiqiao/zhiqiao-skills)
- 国内免翻墙文档直读：[https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/llms.txt](https://api.zhiqiaocaijing.com/zhiqiaoAgent/open-kit/llms.txt)
- 智桥官网：[https://www.zhiqiaoai.com](https://www.zhiqiaoai.com)

## 安装与运行

环境要求：Python `>=3.10`（依赖约束：`mcp>=1.0,<2`、`httpx>=0.27`）。

在 `mcp-server/` 目录执行可编辑安装：

```bash
python -m venv .venv
.venv/bin/python -m pip install -e .    # Windows: .venv\Scripts\python -m pip install -e .
```

如需运行本地离线单测，安装测试依赖：

```bash
.venv/bin/python -m pip install -e ".[test]"    # Windows: .venv\Scripts\python -m pip install -e ".[test]"
```

也可以在仓库根目录直接安装：

```bash
pip install ./mcp-server
```

## 凭据与 MCP 客户端配置

先在仓库根目录运行 `python3 setup_key.py`（无桌面环境用 `--cli`）走系统原生加密存储保存 API Key，再在 MCP 客户端配置中写入：

```json
{
  "mcpServers": {
    "zhiqiao-skills": {
      "command": "zhiqiao-open-mcp"
    }
  }
}
```

如需通过环境变量覆盖，兼容 `ZHIQIAO_API_KEY`（或 `ZHIQIAO_OPEN_API_KEY`）；切勿在代码、日志或配置文件中写入明文 Key。

## 许可证

本项目基于 MIT License 开源，详见仓库根目录 `LICENSE`。
