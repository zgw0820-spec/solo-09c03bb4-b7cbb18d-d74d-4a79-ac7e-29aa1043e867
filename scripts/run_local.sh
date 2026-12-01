#!/usr/bin/env bash
# 无 Docker 的本地自测：在本机起 mockdns + 两个目标 + API，然后跑冒烟。
# 用法:  PYTHON=/tmp/probe-venv/bin/python scripts/run_local.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-python3}"
LOG=/tmp/probe-local
PIDS=()

cleanup() {
  for p in "${PIDS[@]:-}"; do
    [ -n "$p" ] && kill "$p" 2>/dev/null || true
  done
}
trap cleanup EXIT

mkdir -p "$LOG"

echo "== 启动 mockdns (127.0.0.1:15353/udp) =="
RULES_FILE="$ROOT/local/rules.local.json" LISTEN_HOST=127.0.0.1 LISTEN_PORT=15353 \
  "$PY" "$ROOT/mockdns/mock_dns.py" >"$LOG/mockdns.log" 2>&1 &
PIDS+=($!)

echo "== 启动 target-v4only (127.0.0.1:18080) =="
PORT=18080 BIND_V6=0 "$PY" "$ROOT/target/server.py" >"$LOG/target-v4.log" 2>&1 &
PIDS+=($!)

echo "== 启动 target-dual (127.0.0.1+::1 端口 18081) =="
PORT=18081 "$PY" "$ROOT/target/server.py" >"$LOG/target-dual.log" 2>&1 &
PIDS+=($!)

echo "== 启动 API (127.0.0.1:8000) =="
cd "$ROOT/app"
DNS_SERVERS=127.0.0.1 DNS_PORT=15353 PRESETS_FILE="$ROOT/local/presets.local.json" \
  "$PY" -m uvicorn main:app --host 127.0.0.1 --port 8000 >"$LOG/api.log" 2>&1 &
PIDS+=($!)
cd "$ROOT"

echo "== 冒烟测试 =="
API=http://127.0.0.1:8000 SMOKE_MODE=local "$PY" "$ROOT/scripts/smoke.py"
