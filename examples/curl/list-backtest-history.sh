#!/usr/bin/env sh
set -eu

API_KEY="${ZHIQIAO_API_KEY:-${ZHIQIAO_OPEN_API_KEY:-}}"
: "${API_KEY:?Set ZHIQIAO_API_KEY first}"
BASE_URL="${ZHIQIAO_BASE_URL:-${ZHIQIAO_OPEN_BASE_URL:-https://api.zhiqiaocaijing.com}}"

# 查询当前用户的回测历史摘要（免费只读，需 strategy:backtest:read）。
curl --fail-with-body --silent --show-error \
  --request POST "${BASE_URL}/quant/backtest/history/list/" \
  --header "X-Api-Key: ${API_KEY}" \
  --header "Content-Type: application/json" \
  --header "Accept: application/json" \
  --data '{
    "page": 1,
    "page_size": 10
  }'
