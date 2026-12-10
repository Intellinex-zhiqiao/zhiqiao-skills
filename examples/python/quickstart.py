"""直连智桥公网 API：读取数据目录、策略列表并可选执行自然语言取数。"""

from __future__ import annotations

import os
import uuid

import httpx

BASE_URL = (
    os.getenv("ZHIQIAO_BASE_URL")
    or os.getenv("ZHIQIAO_OPEN_BASE_URL")
    or "https://api.zhiqiaocaijing.com"
)
API_KEY = os.getenv("ZHIQIAO_API_KEY") or os.environ["ZHIQIAO_OPEN_API_KEY"]
HEADERS = {"X-Api-Key": API_KEY, "Accept": "application/json"}


def main() -> None:
    with httpx.Client(base_url=BASE_URL, headers=HEADERS, timeout=60) as client:
        # 1. 免费只读：获取因子库一级大类（需 data:factor:read）
        catalog_resp = client.get("/quant/data/catalog/")
        catalog_resp.raise_for_status()
        categories = catalog_resp.json().get("data", {}).get("categories", [])
        print("catalog categories:", len(categories))

        # 2. 免费只读：获取当前用户的策略列表（需 strategy:config:read）
        strat_resp = client.post("/quant/listStrategiesBySession/", json={})
        strat_resp.raise_for_status()
        strategies = strat_resp.json().get("data", [])
        print("strategies:", len(strategies) if isinstance(strategies, list) else strategies)

        # 3. 收费取数示例：仅在显式设置 ZHIQIAO_EXTRACT_QUERY 时执行
        query = os.getenv("ZHIQIAO_EXTRACT_QUERY")
        if query:
            ext_resp = client.post(
                "/zhiqiaoAgent/api/data/extract",
                headers={"Idempotency-Key": str(uuid.uuid4())},
                json={"query": query, "max_rows": 10},
            )
            ext_resp.raise_for_status()
            data = ext_resp.json().get("data", {})
            print("extract task_id:", data.get("task_id"), "groups:", len(data.get("groups", [])))


if __name__ == "__main__":
    main()
