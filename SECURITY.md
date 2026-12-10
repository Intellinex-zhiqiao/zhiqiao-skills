# 安全策略

## 报告漏洞

如发现安全漏洞，请勿直接创建公开 Issue，也不要在报告中附带真实 API Key、用户 JWT、验证码、个人数据或完整请求头。

请通过以下公开私密渠道之一提交报告：

- 本仓库的 GitHub Security Advisories（私密漏洞报告入口）：`https://github.com/Intellinex-zhiqiao/zhiqiao-skills/security/advisories/new`
- 官方安全联络邮箱：`jakelin@zhiqiaoai.com`

报告请包含受影响版本、最小复现步骤、影响说明以及已脱敏证据。

## 凭据处理

- API Key 仅从 `ZHIQIAO_API_KEY`（兼容 `ZHIQIAO_OPEN_API_KEY`）环境变量读取。
- MCP Server 不记录、不返回、不嵌入 API Key。
- `.env` 与本地交接文档已在 `.gitignore` 中忽略；`.env.example` 仅含占位值。
- 控制台申领的 API Key 明文仅在创建响应中出现一次，列表仅返回非敏感前缀与 `token_hash`。
- Agent 不得索取、保存或代理用户主站 JWT 与验证码。

## 网络边界

SDK、MCP 和示例默认直连公网 `https://api.zhiqiaocaijing.com`。`ZHIQIAO_BASE_URL` 仅用于切换公共域名或开发者自有测试替身，不得配置为公司内部服务地址。

## 公开前检查

运行：

```bash
python -X utf8 scripts/scan_secrets.py
```

扫描失败必须阻断发布。发布前还应完成人工审查、依赖漏洞检查和 API 契约审查。

## 支持范围

安全修复覆盖当前最新主分支版本；不承诺针对历史未维护版本的向后移植。
