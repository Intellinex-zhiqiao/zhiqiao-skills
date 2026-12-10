#!/usr/bin/env sh
set -eu

API_KEY="${ZHIQIAO_API_KEY:-${ZHIQIAO_OPEN_API_KEY:-}}"
: "${API_KEY:?Set ZHIQIAO_API_KEY first}"
BASE_URL="${ZHIQIAO_BASE_URL:-${ZHIQIAO_OPEN_BASE_URL:-https://api.zhiqiaocaijing.com}}"
IDEMPOTENCY_KEY="$(python -c 'import uuid; print(uuid.uuid4())')"

# 自然语言一步提取结构化数据（收费，扣算力，全失败自动释放）。
# 仅在用户明确确认参数与费用后运行。
curl --fail-with-body --silent --show-error \
  --request POST "${BASE_URL}/zhiqiaoAgent/api/data/extract" \
  --header "X-Api-Key: ${API_KEY}" \
  --header "Content-Type: application/json" \
  --header "Accept: application/json" \
  --header "Idempotency-Key: ${IDEMPOTENCY_KEY}" \
  --data '{
    "query": "查询贵州茅台近5个交易日的收盘价",
    "max_rows": 10
  }'
