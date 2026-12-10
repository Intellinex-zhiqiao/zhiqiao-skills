const baseUrl =
  process.env.ZHIQIAO_BASE_URL ??
  process.env.ZHIQIAO_OPEN_BASE_URL ??
  "https://api.zhiqiaocaijing.com";
const apiKey =
  process.env.ZHIQIAO_API_KEY ?? process.env.ZHIQIAO_OPEN_API_KEY;

if (!apiKey) {
  throw new Error("ZHIQIAO_API_KEY is required");
}

async function request(
  method: "GET" | "POST",
  path: string,
  body?: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  const headers: Record<string, string> = {
    "X-Api-Key": apiKey,
    Accept: "application/json",
  };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }

  const response = await fetch(`${baseUrl}${path}`, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });

  if (!response.ok) {
    const requestId = response.headers.get("x-request-id") ?? "unknown";
    throw new Error(`Public API request failed (${response.status}, ${requestId})`);
  }
  return (await response.json()) as Record<string, unknown>;
}

async function main(): Promise<void> {
  // 1. 免费只读：读取因子库大类（需 data:factor:read）
  const catalog = await request("GET", "/quant/data/catalog/");
  console.log("catalog:", catalog.data);

  // 2. 免费只读：读取当前用户策略列表（需 strategy:config:read）
  const strategies = await request("POST", "/quant/listStrategiesBySession/", {});
  console.log("strategies:", strategies.data);
}

main().catch((error: unknown) => {
  // 不打印请求配置，避免凭据进入日志。
  console.error(error instanceof Error ? error.message : "Unexpected error");
  process.exitCode = 1;
});
