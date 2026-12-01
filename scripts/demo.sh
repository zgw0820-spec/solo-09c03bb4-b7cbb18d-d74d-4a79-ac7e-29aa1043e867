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

# ---------------------------------------------------------------- 端口预约
echo
echo '=== 8. 端口冲突：申请已在监听的 8000 → 409，并说明已释放的族 ==='
curl -sS -X POST "$API/api/reservations" -H 'Content-Type: application/json' -d '{"port":8000}' | $PP
echo
PORT="${RES_PORT:-19500}"
PORT_NEXT=$((PORT + 1))
echo "=== 9. 申请双栈端口 ${PORT}：启用前两族连接都被拒绝 ==="
RESP=$(curl -sS -X POST "$API/api/reservations" -H 'Content-Type: application/json' -d "{\"port\":${PORT}}")
echo "$RESP" | $PP
RID=$(printf '%s' "$RESP" | python3 -c 'import json,sys; print(json.load(sys.stdin)["reservation_id"])')
echo
echo "--- 启用前试连 127.0.0.1:${PORT}（应失败）---"
curl -sS "$API/api/probe?host=127.0.0.1&port=${PORT}&timeout_ms=1000" | tr -d '\n'; echo
echo "--- 启用前试连 ::1:${PORT}（应失败）---"
curl -sS --get "$API/api/probe" --data-urlencode 'host=::1' --data "port=${PORT}&timeout_ms=1000" | tr -d '\n'; echo
echo
echo "=== 10. 凭预约号启用 → 双栈监听，用现有 /api/probe 核验 ==="
curl -sS -X POST "$API/api/reservations/${RID}/activate" | $PP
echo
for HOST in 127.0.0.1 ::1; do
  echo "--- 试连 ${HOST}:${PORT}（应成功）---"
  curl -sS --get "$API/api/probe" --data-urlencode "host=${HOST}" --data "port=${PORT}&timeout_ms=1500" | tr -d '\n'; echo
done
echo
echo "=== 11. 演练结束按号关闭目标 → 两族重新被拒绝；旧号 410 ==="
curl -sS -X POST "$API/api/reservations/${RID}/release" | $PP
echo
curl -sS "$API/api/probe?host=127.0.0.1&port=${PORT}&timeout_ms=1000" | tr -d '\n'; echo
curl -sS -o /dev/null -w '旧号再次启用 → HTTP %{http_code}\n' \
  -X POST "$API/api/reservations/${RID}/activate"
echo
echo "=== 12. 过期复用：申请 ${PORT_NEXT} 后不启用，满 30 秒自动释放，再分给新预约 ==="
EXPIRE=$(curl -sS -X POST "$API/api/reservations" -H 'Content-Type: application/json' -d "{\"port\":${PORT_NEXT}}")
echo "$EXPIRE" | $PP
EXID=$(printf '%s' "$EXPIRE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["reservation_id"])')
echo "不启用，等待 30 秒……"
sleep 31
curl -sS -o /dev/null -w '过期号查询 → HTTP %{http_code}（410 表示已自动释放）\n' \
  "$API/api/reservations/${EXID}"
NEW=$(curl -sS -X POST "$API/api/reservations" -H 'Content-Type: application/json' -d "{\"port\":${PORT_NEXT}}")
echo "$NEW" | $PP
NEWID=$(printf '%s' "$NEW" | python3 -c 'import json,sys; print(json.load(sys.stdin)["reservation_id"])')
curl -sS -o /dev/null -w '过期号启用 → HTTP %{http_code}（410，不能碰新预约）\n' \
  -X POST "$API/api/reservations/${EXID}/activate"
curl -sS -X POST "$API/api/reservations/${NEWID}/activate" | $PP
curl -sS -X POST "$API/api/reservations/${NEWID}/release" >/dev/null
echo "新预约已启用并关闭；旧号全程未影响同端口新预约。"
