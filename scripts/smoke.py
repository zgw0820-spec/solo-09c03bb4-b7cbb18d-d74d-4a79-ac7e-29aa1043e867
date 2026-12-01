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
import urllib.error
import urllib.request

API = os.environ.get("API", "http://127.0.0.1:8000")
MODE = os.environ.get("SMOKE_MODE", "docker")
RES_PORT = int(os.environ.get("SMOKE_RESERVATION_PORT", "19100"))
# 过期复用场景要等满 API 的预约时限（默认 30 秒），较慢，默认不跑
SMOKE_EXPIRY = os.environ.get("SMOKE_EXPIRY", "0") == "1"

RESULTS = []


def check(name, cond, info=""):
    RESULTS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'} {name}" + (f"  [{info}]" if info else ""))


def api_call(method, path, body=None, timeout=30):
    """返回 (status, json)；HTTP 错误码也作为正常结果返回，便于断言 409/410。"""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        API + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            payload = json.load(e)
        except Exception:
            payload = {"raw": e.read().decode(errors="replace")}
        return e.code, payload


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

    check_reservations()

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    if failed:
        print("failed:", ", ".join(failed))
        return 1
    return 0


def probe_fails(port, host):
    r = probe(host=host, port=port, timeout_ms=1000)
    check(f"预约 {port}: {host} 被拒绝", not r["ok"], f"reason={r.get('reason')}")


def check_reservations():
    """端口预约：冲突回滚、双栈监听核验、按号关闭、过期复用。"""
    print()
    port = RES_PORT

    # 11. 与 API 自身已监听的端口冲突 → 409；说明冲突族与本次已释放的族
    _, body = api_call("POST", "/api/reservations", {"port": 8000})
    check("conflict: 8000 已在监听 → 409",
          body.get("code") == "port_conflict", json.dumps(body, ensure_ascii=False))
    check("conflict: 报告冲突族与已释放族",
          bool(body.get("family")) and isinstance(body.get("released"), list),
          json.dumps({"family": body.get("family"), "released": body.get("released")},
                     ensure_ascii=False))

    # 12. 申请双栈端口：启用前两族连接都被拒绝
    status, resv = api_call("POST", "/api/reservations", {"port": port})
    rid = resv.get("reservation_id")
    check("reserve: 201 且双族已占", status == 201 and resv.get("state") == "reserved"
          and resv.get("families", {}).get("ipv4", {}).get("status") == "bound"
          and resv.get("families", {}).get("ipv6", {}).get("status") == "bound",
          json.dumps(resv, ensure_ascii=False))
    probe_fails(port, "127.0.0.1")
    probe_fails(port, "::1")
    _, dup = api_call("POST", "/api/reservations", {"port": port})
    check("reserve: 同端口重复申请 409",
          dup.get("code") == "port_conflict", json.dumps(dup, ensure_ascii=False))

    # 13. 凭预约号启用 → 双栈监听，用现有 /api/probe 核验两族连通
    status, act = api_call("POST", f"/api/reservations/{rid}/activate")
    check("activate: 双栈监听", status == 200 and act.get("listening") is True
          and act.get("families", {}).get("ipv4", {}).get("status") == "listening"
          and act.get("families", {}).get("ipv6", {}).get("status") == "listening",
          json.dumps(act, ensure_ascii=False))
    for host, fam in (("127.0.0.1", "ipv4"), ("::1", "ipv6")):
        r = probe(host=host, port=port, timeout_ms=1500)
        check(f"activate: {host} 连通", r["ok"] and r["selected"]["family"] == fam,
              json.dumps(r.get("selected"), ensure_ascii=False))
    _, body = api_call("POST", "/api/reservations", {"port": port})
    check("activate: 监听中重复申请 409",
          body.get("code") == "port_conflict", json.dumps(body, ensure_ascii=False))

    # 14. 演练结束按号关闭 → 两族连接重新被拒绝；旧号不能再用
    status, rel = api_call("POST", f"/api/reservations/{rid}/release")
    check("release: 已关闭", status == 200 and rel.get("state") == "closed"
          and rel.get("close_reason") == "closed_by_request",
          json.dumps(rel, ensure_ascii=False))
    probe_fails(port, "127.0.0.1")
    probe_fails(port, "::1")
    for action in ("activate", "release"):
        status, body = api_call("POST", f"/api/reservations/{rid}/{action}")
        check(f"release: 旧预约号 {action} → 410",
              status == 410 and body.get("code") == "reservation_closed",
              json.dumps(body, ensure_ascii=False))

    # 15. 同一端口释放后立即复用（TIME_WAIT 期间也可申请）
    status, resv2 = api_call("POST", "/api/reservations", {"port": port})
    rid2 = resv2.get("reservation_id")
    check("reuse: 同端口可再次申请",
          status == 201 and resv2.get("state") == "reserved",
          json.dumps(resv2, ensure_ascii=False))
    _, act2 = api_call("POST", f"/api/reservations/{rid2}/activate")
    r4 = probe(host="127.0.0.1", port=port, timeout_ms=1500)
    r6 = probe(host="::1", port=port, timeout_ms=1500)
    check("reuse: 双栈重新连通", r4["ok"] and r6["ok"],
          json.dumps(r4.get("selected"), ensure_ascii=False))
    api_call("POST", f"/api/reservations/{rid2}/release")

    if SMOKE_EXPIRY:
        check_expiry(port + 1)


def check_expiry(port):
    """过期复用：A 未启用满时限 → 自动释放；同端口分给 B；旧号不能启用/关闭 B。"""
    status, a = api_call("POST", "/api/reservations", {"port": port})
    check("expiry: A 申请成功", status == 201, json.dumps(a))
    rid_a = a.get("reservation_id")
    ttl = float(a.get("ttl_s") or 30)
    deadline = time.time() + ttl + 15
    gone = None
    while time.time() < deadline:
        time.sleep(1)
        status, body = api_call("GET", f"/api/reservations/{rid_a}")
        if status == 410:
            gone = body
            break
    check("expiry: 未启用按时自动释放", gone is not None
          and gone.get("reservation", {}).get("state") == "expired",
          json.dumps(gone))

    status, b = api_call("POST", "/api/reservations", {"port": port})
    check("expiry: 同端口分给新预约 B", status == 201, json.dumps(b))
    rid_b = b.get("reservation_id")
    for action in ("activate", "release"):
        status, body = api_call("POST", f"/api/reservations/{rid_a}/{action}")
        check(f"expiry: 过期号 A {action} → 410",
              status == 410 and body.get("code") == "reservation_expired",
              json.dumps(body))
    status, bb = api_call("GET", f"/api/reservations/{rid_b}")
    check("expiry: B 未受影响", status == 200 and bb.get("state") == "reserved",
          json.dumps(bb))
    status, act = api_call("POST", f"/api/reservations/{rid_b}/activate")
    r4 = probe(host="127.0.0.1", port=port, timeout_ms=1500)
    r6 = probe(host="::1", port=port, timeout_ms=1500)
    check("expiry: B 启用后双栈连通", status == 200 and r4["ok"] and r6["ok"],
          json.dumps(r4.get("selected")))
    api_call("POST", f"/api/reservations/{rid_b}/release")


if __name__ == "__main__":
    sys.exit(main())
