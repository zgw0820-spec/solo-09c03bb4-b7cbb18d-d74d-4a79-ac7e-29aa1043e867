#!/bin/sh
set -e

# DELAY_MS 非空时给 eth0 出口加 netem 延迟，模拟慢建连（SYN-ACK 被推迟）。
if [ -n "$DELAY_MS" ] && [ "$DELAY_MS" != "0" ]; then
  echo "[entrypoint] tc netem delay ${DELAY_MS}ms on eth0"
  tc qdisc add dev eth0 root netem delay "${DELAY_MS}ms" \
    || echo "[entrypoint] WARNING: tc failed (需要 cap_add: NET_ADMIN)"
fi

exec python3 /server.py
