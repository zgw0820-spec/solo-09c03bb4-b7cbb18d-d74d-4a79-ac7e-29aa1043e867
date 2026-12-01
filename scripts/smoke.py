#!/usr/bin/env python3
"""端到端冒烟测试：对运行中的试连 API 发起一组场景请求并校验。

用法：
  API=http://127.0.0.1:8000 SMOKE_MODE=docker python3 scripts/smoke.py
  API=http://127.0.0.1:8000 SMOKE_MODE=local  python3 scripts/smoke.py

docker 模式对应 docker-compose 全套环境（含 netem 慢建连）；
local 模式对应 scripts/run_local.sh 的本地环境（无 netem，跳过慢建连时序断言）。
"""

import json
import os
import sys
import time
import urllib.request

API = os.environ.get("API", "http://127.0.0.1:8000")
MODE = os.environ.get("SMOKE_MODE", "docker")

RESULTS = []


def check(name, cond, info=""):
    RESULTS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'} {name}" + (f"  [{info}]" if info else ""))


def probe(**kw):
    req = urllib.request.Request(
        API + "/api/probe",
        data=json.dumps(kw).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def wait_ready(timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(API + "/healthz", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(1)
    return False


def main():
    if not wait_ready():
        print("API 未就绪:", API)
        return 1
    print(f"smoke against {API} (mode={MODE})\n")

    # 1. 双栈都快 → IPv6 优先
    r = probe(site="fast", timeout_ms=2000)
    check("fast: IPv6 胜出", r["ok"] and r["selected"]["family"] == "ipv6",
          json.dumps(r["selected"]))
    check("fast: 只拨一族", len(r["attempts"]) == 1, str(r["attempts"]))

    # 2. 慢解析：AAAA 晚到 200ms → 50ms 宽限到点后 IPv4 胜出
    r = probe(site="slowdns", timeout_ms=2000)
    started = r["attempts"][0]["started_ms"] if r["attempts"] else -1
    check("slowdns: IPv4 胜出", r["ok"] and r["selected"]["family"] == "ipv4",
          json.dumps(r["selected"]))
    check("slowdns: 50ms 宽限后开拨", 35 <= started <= 150, f"started_ms={started}")

    # 3. 慢建连：v6 握手 400ms → 250ms 后 IPv4 补试胜出（仅 docker 有 netem）
    if MODE == "docker":
        r = probe(site="slowv6", timeout_ms=3000)
        v6 = r["attempts"][0] if r["attempts"] else {}
        v4 = r["attempts"][1] if len(r["attempts"]) > 1 else {}
        gap = (v4.get("started_ms") or 0) - (v6.get("started_ms") or 0)
        check("slowv6: IPv4 补试胜出",
              r["ok"] and r["selected"]["family"] == "ipv4",
              json.dumps(r["selected"]))
        check("slowv6: 250ms 补试节奏", 200 <= gap <= 400, f"gap={gap}ms")
        check("slowv6: v6 被取消", v6.get("status") == "cancelled", str(v6))

    # 4. 仅 A → 直接 IPv4（不等 50ms）
    r = probe(site="v4only", timeout_ms=2000)
    started = r["attempts"][0]["started_ms"] if r["attempts"] else 999
    check("v4only: IPv4 胜出", r["ok"] and r["selected"]["family"] == "ipv4")
    check("v4only: 未等宽限", started < 45, f"started_ms={started}")

    # 5. 仅 AAAA → IPv6
    r = probe(site="v6only", timeout_ms=2000)
    check("v6only: IPv6 胜出", r["ok"] and r["selected"]["family"] == "ipv6")

    # 6. v6 拒绝 → 立即 IPv4 补试
    r = probe(site="fail6", timeout_ms=2000)
    v6 = r["attempts"][0] if r["attempts"] else {}
    check("fail6: IPv4 补试胜出", r["ok"] and r["selected"]["family"] == "ipv4")
    check("fail6: v6 首拨失败", v6.get("status") == "failed", str(v6))

    # 7. 两族均失败 → 说明原因
    r = probe(site="allfail", timeout_ms=2000)
    check("allfail: 报告失败", not r["ok"] and r["reason"] == "all_attempts_failed",
          r.get("reason"))
    check("allfail: 有原因说明", bool(r.get("detail")), r.get("detail"))

    # 8. 黑洞 → 总超时（部分环境 ARP/NDP 快速失败也算合理的失败）
    r = probe(site="blackhole", timeout_ms=800)
    check("blackhole: 未连通", not r["ok"], r.get("reason"))
    check("blackhole: 原因合理", r["reason"] in ("total_timeout", "all_attempts_failed"),
          r.get("reason"))

    # 9. NXDOMAIN → DNS 失败
    r = probe(site="nxdomain", timeout_ms=2000)
    check("nxdomain: dns_failed", not r["ok"] and r["reason"] == "dns_failed",
          r.get("reason"))

    # 10. IP 字面量直连
    literal = "172.30.0.10" if MODE == "docker" else "127.0.0.1"
    port = 80 if MODE == "docker" else 18081
    r = probe(host=literal, port=port, timeout_ms=2000)
    check("literal: 直连成功", r["ok"] and r["selected"]["address"] == literal,
          json.dumps(r.get("selected")))

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    if failed:
        print("failed:", ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
