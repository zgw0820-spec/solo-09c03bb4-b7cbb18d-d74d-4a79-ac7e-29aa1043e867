#!/usr/bin/env python3
"""引擎单元测试：用注入的假 resolve/connect 做确定性验证。

运行：python3 tests/test_engine.py
不依赖 pytest 与第三方库（engine 仅用标准库）。
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from engine import DnsNxdomain, DnsTimeout, HappyEyeballsProbe  # noqa: E402


# ---------------------------------------------------------------- 假实现

class FakeSocket:
    def __init__(self, family, address):
        self.family = family
        self.address = address
        self.closed = False

    def close(self):
        self.closed = True


def fake_resolve(behavior):
    """behavior: {rdtype: (delay_s, addrs列表 或 异常)}"""
    async def resolve(host, rdtype):
        delay, result = behavior[rdtype]
        if delay:
            await asyncio.sleep(delay)
        if isinstance(result, Exception):
            raise result
        return result
    return resolve


class FakeConnect:
    """behavior: {family: (delay_s, None=成功 或 异常)}；late_success=True 的族
    在被取消时假装内核已完成握手、照常返回已连接套接字（模拟迟到连通）。"""

    def __init__(self, behavior, late_success=()):
        self.behavior = behavior
        self.late_success = set(late_success)
        self.sockets = []

    async def __call__(self, family, address, port, registry):
        delay, outcome = self.behavior[family]
        sock = FakeSocket(family, address)
        registry.add(sock)
        self.sockets.append(sock)
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            if family in self.late_success:
                return sock  # 迟到连通：取消到来时握手已完成
            registry.discard(sock)
            sock.close()
            raise
        if isinstance(outcome, Exception):
            registry.discard(sock)
            sock.close()
            raise outcome
        return sock


BOTH_OK = {"A": (0, ["192.0.2.1"]), "AAAA": (0, ["2001:db8::1"])}


def make_probe(resolve, connect, timeout=2.0):
    return HappyEyeballsProbe(
        "host.test", 80,
        total_timeout_s=timeout, resolve=resolve, connect=connect)


# ---------------------------------------------------------------- 测试用例

async def test_both_ready_v6_wins():
    c = FakeConnect({"ipv4": (0.01, None), "ipv6": (0.01, None)})
    r = await make_probe(fake_resolve(BOTH_OK), c).run()
    assert r["ok"] and r["selected"]["family"] == "ipv6", r
    assert r["selected"]["address"] == "2001:db8::1"
    assert len(r["attempts"]) == 1, r["attempts"]  # 只拨了 v6
    assert all(s.closed for s in c.sockets), "胜者连接也应关闭"


async def test_a_first_aaaa_within_grace():
    # A 立即到，AAAA 20ms 后到（<50ms 宽限）→ 仍拨 IPv6
    res = fake_resolve({"A": (0, ["192.0.2.1"]), "AAAA": (0.02, ["2001:db8::1"])})
    c = FakeConnect({"ipv4": (0.01, None), "ipv6": (0.01, None)})
    r = await make_probe(res, c).run()
    assert r["ok"] and r["selected"]["family"] == "ipv6", r
    assert r["attempts"][0]["family"] == "ipv6", r["attempts"]


async def test_a_first_aaaa_late_grace_expires():
    # A 立即到，AAAA 200ms 后才到 → 50ms 宽限到点拨 IPv4
    res = fake_resolve({"A": (0, ["192.0.2.1"]), "AAAA": (0.2, ["2001:db8::1"])})
    c = FakeConnect({"ipv4": (0.01, None), "ipv6": (0.01, None)})
    r = await make_probe(res, c).run()
    assert r["ok"] and r["selected"]["family"] == "ipv4", r
    started = r["attempts"][0]["started_ms"]
    assert 35 <= started <= 120, f"IPv4 应在 50ms 宽限到点后开拨，实际 {started}ms"


async def test_aaaa_absent_no_grace_wait():
    # A 到、AAAA 立即 NODATA → 不等 50ms，直接 IPv4
    res = fake_resolve({"A": (0, ["192.0.2.1"]), "AAAA": (0, [])})
    c = FakeConnect({"ipv4": (0.01, None), "ipv6": (0.01, None)})
    r = await make_probe(res, c).run()
    assert r["ok"] and r["selected"]["family"] == "ipv4", r
    assert r["attempts"][0]["started_ms"] < 40, r["attempts"]


async def test_hedge_slow_v6():
    # v6 建连 400ms：250ms 未连通 → IPv4 补试胜出；v6 被取消并关闭
    res = fake_resolve(BOTH_OK)
    c = FakeConnect({"ipv4": (0.01, None), "ipv6": (0.4, None)})
    r = await make_probe(res, c).run()
    assert r["ok"] and r["selected"]["family"] == "ipv4", r
    v6, v4 = r["attempts"][0], r["attempts"][1]
    assert v6["family"] == "ipv6" and v6["status"] == "cancelled", v6
    gap = v4["started_ms"] - v6["started_ms"]
    assert 220 <= gap <= 330, f"IPv4 应在 250ms 补试，实际间隔 {gap}ms"
    assert all(s.closed for s in c.sockets), "所有连接都应关闭"


async def test_first_fail_fast_backup():
    # v6 立即拒绝 → 立即用 IPv4 补试
    res = fake_resolve(BOTH_OK)
    c = FakeConnect({"ipv4": (0.01, None),
                     "ipv6": (0.005, ConnectionRefusedError("refused"))})
    r = await make_probe(res, c).run()
    assert r["ok"] and r["selected"]["family"] == "ipv4", r
    v6, v4 = r["attempts"][0], r["attempts"][1]
    assert v6["status"] == "failed", v6
    assert v4["started_ms"] < 100, f"失败后应立即补试，实际 {v4['started_ms']}ms"


async def test_first_fail_addr_late():
    # v6 立即失败，A 记录 100ms 后才到 → 拿到地址再拨
    res = fake_resolve({"A": (0.1, ["192.0.2.1"]), "AAAA": (0, ["2001:db8::1"])})
    c = FakeConnect({"ipv4": (0.01, None),
                     "ipv6": (0.005, ConnectionRefusedError("refused"))})
    r = await make_probe(res, c).run()
    assert r["ok"] and r["selected"]["family"] == "ipv4", r
    v4 = r["attempts"][1]
    assert 80 <= v4["started_ms"] <= 180, f"A 到了才补试，实际 {v4['started_ms']}ms"


async def test_all_fail():
    res = fake_resolve(BOTH_OK)
    c = FakeConnect({"ipv4": (0.01, ConnectionRefusedError("no")),
                     "ipv6": (0.01, ConnectionRefusedError("no"))})
    r = await make_probe(res, c).run()
    assert not r["ok"] and r["reason"] == "all_attempts_failed", r
    assert r["detail"], "应说明失败原因"
    assert all(s.closed for s in c.sockets)


async def test_dns_both_nxdomain():
    res = fake_resolve({"A": (0, DnsNxdomain("nx")), "AAAA": (0, DnsNxdomain("nx"))})
    c = FakeConnect({})
    r = await make_probe(res, c).run()
    assert not r["ok"] and r["reason"] == "dns_failed", r
    assert not r["attempts"], "没有地址不应拨号"


async def test_total_timeout():
    res = fake_resolve(BOTH_OK)
    c = FakeConnect({"ipv4": (5.0, None), "ipv6": (5.0, None)})
    r = await make_probe(res, c, timeout=0.3).run()
    assert not r["ok"] and r["reason"] == "total_timeout", r
    assert 250 <= r["elapsed_ms"] <= 600, r["elapsed_ms"]
    assert all(s.closed for s in c.sockets), "超时后所有连接都应关闭"


async def test_dns_timeout():
    res = fake_resolve({"A": (0.05, DnsTimeout("t")), "AAAA": (0.05, DnsTimeout("t"))})
    r = await make_probe(res, FakeConnect({})).run()
    assert not r["ok"] and r["reason"] == "dns_failed", r
    assert r["dns"]["ipv4"]["status"] == "dns_timeout", r["dns"]


async def test_late_success_closed():
    # v6 慢（400ms）且取消时假装已连通 → 记为迟到连通并关闭
    res = fake_resolve(BOTH_OK)
    c = FakeConnect({"ipv4": (0.01, None), "ipv6": (0.4, None)},
                    late_success={"ipv6"})
    r = await make_probe(res, c).run()
    assert r["ok"] and r["selected"]["family"] == "ipv4", r
    v6 = r["attempts"][0]
    assert v6["status"] == "succeeded_late", v6
    assert all(s.closed for s in c.sockets), "迟到连通的套接字也必须关闭"


async def test_ip_literal_skips_dns():
    async def boom(host, rdtype):
        raise AssertionError("IP 字面量不应查 DNS")
    c = FakeConnect({"ipv4": (0.01, None), "ipv6": (0.01, None)})
    p = HappyEyeballsProbe("192.0.2.9", 80, total_timeout_s=1.0,
                           resolve=boom, connect=c)
    r = await p.run()
    assert r["ok"] and r["selected"]["family"] == "ipv4", r
    assert r["dns"]["ipv6"]["status"] == "skipped", r["dns"]


async def test_v6only():
    res = fake_resolve({"A": (0, []), "AAAA": (0, ["2001:db8::1"])})
    c = FakeConnect({"ipv4": (0.01, None), "ipv6": (0.01, None)})
    r = await make_probe(res, c).run()
    assert r["ok"] and r["selected"]["family"] == "ipv6", r


# ---------------------------------------------------------------- 运行器

async def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            await t()
            print(f"PASS {t.__name__}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
