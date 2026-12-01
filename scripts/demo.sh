#!/usr/bin/env bash
# 本地演示请求：重现慢解析与慢建连（需先 docker compose up -d --build）。
set -euo pipefail

API="${API:-http://127.0.0.1:8000}"
if command -v jq >/dev/null 2>&1; then PP="jq"; else PP="cat"; fi

req() {  # req <json-body>
  curl -sS "$API/api/probe" -H 'Content-Type: application/json' -d "$1" | $PP
}

echo '=== 1. 慢解析：AAAA 晚到 200ms → 等满 50ms 宽限后拨 IPv4 ==='
req '{"site":"slowdns","timeout_ms":2000}'
echo
echo '=== 2. 慢建连：IPv6 握手约 400ms → 250ms 未连通，IPv4 补试胜出 ==='
req '{"site":"slowv6","timeout_ms":3000}'
echo
echo '=== 3. 双栈都快：IPv6 优先 ==='
req '{"site":"fast","timeout_ms":2000}'
echo
echo '=== 4. IPv6 首拨失败（拒绝）→ 立即 IPv4 补试 ==='
req '{"site":"fail6","timeout_ms":2000}'
echo
echo '=== 5. 两族黑洞 → 总超时并说明原因 ==='
req '{"site":"blackhole","timeout_ms":800}'
echo
echo '=== 6. 两族拒绝 → 全部失败并说明原因 ==='
req '{"site":"allfail","timeout_ms":2000}'
echo
echo '=== 7. 自定义目标（非预置站点）==='
req '{"host":"v6only.probe.test","port":80,"timeout_ms":2000}'
