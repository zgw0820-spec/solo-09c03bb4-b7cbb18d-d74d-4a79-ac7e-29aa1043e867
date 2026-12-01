#!/usr/bin/env python3
"""端口预约单元测试：真实套接字，覆盖绑定/冲突/启用/过期/复用。

运行：python3 tests/test_reservations.py
仅用标准库 + app/reservations.py（不加载 FastAPI）。
"""

import asyncio
import os
import socket
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import reservations as R  # noqa: E402
from reservations import (  # noqa: E402
    ActivationFailed,
    InvalidPort,
    PortConflict,
    ReservationGone,
    ReservationManager,
    ReservationNotFound,
)


# ---------------------------------------------------------------- 工具


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def external_listener(port: int, family: str, reuse: bool = True) -> socket.socket:
    """模拟「别人已经占住端口」的外部监听器。"""
    s = socket.socket(
        socket.AF_INET if family == "ipv4" else socket.AF_INET6, socket.SOCK_STREAM)
    if reuse:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if family == "ipv6":
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    s.bind(("127.0.0.1" if family == "ipv4" else "::1", port))
    s.listen(8)
    return s


def can_bind(port: int, family: str) -> bool:
    """端口在指定族上是否可绑定（用独立套接字探测，不占用）。

    绑定通配地址、且**不设** SO_REUSEADDR：这样既能检出通配地址上的占位，
    也符合内核语义——对方即便设置 SO_REUSEADDR，「绑定未监听」的占位
    对不设该选项的绑定仍是互斥的。
    """
    s = socket.socket(
        socket.AF_INET if family == "ipv4" else socket.AF_INET6, socket.SOCK_STREAM)
    if family == "ipv6":
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    try:
        s.bind(("0.0.0.0" if family == "ipv4" else "::", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


async def refused(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout)
    except OSError:
        return True
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:  # noqa: BLE001
        pass
    return False


async def connects(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout)
    except OSError:
        return False
    writer.close()
    try:
        writer.write(b"x")
        await writer.wait_closed()
    except Exception:  # noqa: BLE001
        pass
    return True


# ---------------------------------------------------------------- 申请与冲突


async def test_reserve_binds_both_families_without_listening():
    m = ReservationManager(ttl_s=30)
    port = free_port()
    info = await m.reserve(port)
    try:
        assert info["state"] == "reserved" and info["listening"] is False, info
        assert info["families"]["ipv4"]["status"] == "bound", info
        assert info["families"]["ipv6"]["status"] == "bound", info
        assert info["expires_in_s"] <= 30, info
        # 启用前两族连接都必须被拒绝（套接字未 listen，内核回 RST）
        assert await refused("127.0.0.1", port), "启用前 IPv4 不应连通"
        assert await refused("::1", port), "启用前 IPv6 不应连通"
        # 两族确实被占住：外部独立探针 bind 失败
        assert not can_bind(port, "ipv4"), "IPv4 应已被占"
        assert not can_bind(port, "ipv6"), "IPv6 应已被占"
    finally:
        await m.release(info["reservation_id"])
        await m.shutdown()
    assert can_bind(port, "ipv4") and can_bind(port, "ipv6"), "释放后两族都应可绑定"


async def test_duplicate_reservation_conflicts():
    m = ReservationManager(ttl_s=30)
    port = free_port()
    first = await m.reserve(port)
    try:
        try:
            await m.reserve(port)
            raise AssertionError("同一端口第二次申请应失败")
        except PortConflict as e:
            assert e.status_code == 409 and e.code == "port_conflict", e.payload()
            assert e.fields["port"] == port, e.payload()
            assert first["reservation_id"] in e.message, e.message
    finally:
        await m.release(first["reservation_id"])
        await m.shutdown()


async def test_concurrent_reserve_same_port_one_wins():
    m = ReservationManager(ttl_s=30)
    port = free_port()
    try:
        results = await asyncio.gather(
            m.reserve(port), m.reserve(port), m.reserve(port),
            return_exceptions=True)
        wins = [r for r in results if isinstance(r, dict)]
        loses = [r for r in results if isinstance(r, PortConflict)]
        assert len(wins) == 1 and len(loses) == 2, (wins, loses)
        await m.release(wins[0]["reservation_id"])
    finally:
        await m.shutdown()


async def test_v4_conflict_rolls_back_v6():
    m = ReservationManager(ttl_s=30)
    port = free_port()
    ext = external_listener(port, "ipv4")
    try:
        try:
            await m.reserve(port)
            raise AssertionError("IPv4 被外部监听时应冲突")
        except PortConflict as e:
            assert e.fields["family"] == "ipv4", e.payload()
            assert e.fields["released"] == ["ipv6"], "应释放本次已占的 IPv6"
        assert can_bind(port, "ipv6"), "回滚后 IPv6 必须已释放"
    finally:
        ext.close()
        assert can_bind(port, "ipv4"), "外部监听器释放后 IPv4 可绑定"
        await m.shutdown()


async def test_v6_conflict_rolls_back_v4():
    m = ReservationManager(ttl_s=30)
    port = free_port()
    ext = external_listener(port, "ipv6")
    try:
        try:
            await m.reserve(port)
            raise AssertionError("IPv6 被外部监听时应冲突")
        except PortConflict as e:
            assert e.fields["family"] == "ipv6", e.payload()
            assert e.fields["released"] == [], "IPv6 先绑，失败时尚未占用 IPv4"
        assert can_bind(port, "ipv4"), "回滚后 IPv4 必须仍可用"
    finally:
        ext.close()
        await m.shutdown()


async def test_invalid_port():
    m = ReservationManager(ttl_s=30)
    for bad in (0, -1, 70000):
        try:
            await m.reserve(bad)
            raise AssertionError(f"端口 {bad} 应被拒绝")
        except InvalidPort as e:
            assert e.status_code == 400, e.payload()
    await m.shutdown()


# ---------------------------------------------------------------- 启用与关闭


async def test_activate_listens_both_then_release():
    m = ReservationManager(ttl_s=30)
    port = free_port()
    info = await m.reserve(port)
    act = await m.activate(info["reservation_id"])
    assert act["state"] == "active" and act["listening"] is True, act
    assert act["families"]["ipv4"]["status"] == "listening", act
    assert act["families"]["ipv6"]["status"] == "listening", act
    # 双栈都可连通（用现有试连引擎的建连语义：能完成 TCP 握手）
    assert await connects("127.0.0.1", port), "启用后 IPv4 应可连通"
    assert await connects("::1", port), "启用后 IPv6 应可连通"
    # 重复启用幂等
    again = await m.activate(info["reservation_id"])
    assert again["state"] == "active", again
    rel = await m.release(info["reservation_id"])
    assert rel["state"] == "closed" and rel["close_reason"] == "closed_by_request", rel
    assert rel["connections"] >= 2, rel
    assert await refused("127.0.0.1", port), "关闭后 IPv4 连接应被拒绝"
    assert await refused("::1", port), "关闭后 IPv6 连接应被拒绝"
    await m.shutdown()


async def test_terminal_id_cannot_activate_or_release():
    m = ReservationManager(ttl_s=30)
    port = free_port()
    info = await m.reserve(port)
    await m.release(info["reservation_id"])
    for op in (m.activate, m.release):
        try:
            await op(info["reservation_id"])
            raise AssertionError("已关闭的预约号不应再启用/关闭")
        except ReservationGone as e:
            assert e.status_code == 410 and e.code == "reservation_closed", e.payload()
            assert e.fields["reservation"]["state"] == "closed", e.payload()
    try:
        await m.get("no-such-reservation")
        raise AssertionError("未知预约号应为 404")
    except ReservationNotFound as e:
        assert e.status_code == 404, e.payload()
    await m.shutdown()


async def test_activation_failure_releases_port():
    m = ReservationManager(ttl_s=30)
    port = free_port()
    info = await m.reserve(port)
    original = R.asyncio.start_server
    calls = {"n": 0}

    async def boom(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:          # IPv4 监听器建好后 IPv6 失败
            return await original(*args, **kwargs)
        raise OSError("模拟创建第二个监听器失败")

    R.asyncio.start_server = boom
    try:
        try:
            await m.activate(info["reservation_id"])
            raise AssertionError("监听器创建失败应抛 ActivationFailed")
        except ActivationFailed as e:
            assert e.status_code == 500, e.payload()
    finally:
        R.asyncio.start_server = original
    assert can_bind(port, "ipv4") and can_bind(port, "ipv6"), "启用失败必须释放端口"
    try:
        await m.get(info["reservation_id"])
        raise AssertionError("启用失败后预约号应为终态")
    except ReservationGone as e:
        assert e.fields["reservation"]["state"] == "closed", e.payload()
        assert "activation_failed" in e.fields["reservation"]["close_reason"], e.payload()
    await m.shutdown()


# ---------------------------------------------------------------- 过期与复用


async def test_ttl_expiry_releases_and_reuses_port():
    m = ReservationManager(ttl_s=0.2)
    port = free_port()
    a = await m.reserve(port)
    await asyncio.sleep(0.35)
    snap = await m.snapshot()
    assert snap["count"] == 0, snap
    try:
        await m.get(a["reservation_id"])
        raise AssertionError("过期预约不应仍有效")
    except ReservationGone as e:
        assert e.status_code == 410 and e.code == "reservation_expired", e.payload()
        assert e.fields["reservation"]["close_reason"] == "expired_after_ttl", e.payload()
    assert can_bind(port, "ipv4") and can_bind(port, "ipv6"), "过期必须释放端口"

    # 同一端口分给新预约；旧预约号既不能启用也不能关闭，且不能碰到新预约
    b = await m.reserve(port)
    for op in (m.activate, m.release):
        try:
            await op(a["reservation_id"])
            raise AssertionError("过期预约号不应再启用/关闭")
        except ReservationGone as e:
            assert e.status_code == 410, e.payload()
    bb = await m.get(b["reservation_id"])
    assert bb["state"] == "reserved" and bb["port"] == port, bb
    act = await m.activate(b["reservation_id"])
    assert act["state"] == "active", act
    assert await connects("127.0.0.1", port) and await connects("::1", port)
    # 旧号再试一次，仍不能关闭新预约
    try:
        await m.release(a["reservation_id"])
        raise AssertionError()
    except ReservationGone:
        pass
    still = await m.get(b["reservation_id"])
    assert still["state"] == "active", "旧预约号绝不能关闭同端口的新预约"
    await m.release(b["reservation_id"])
    await m.shutdown()


async def test_activated_reservation_does_not_expire():
    m = ReservationManager(ttl_s=0.2)
    port = free_port()
    info = await m.reserve(port)
    await m.activate(info["reservation_id"])
    await asyncio.sleep(0.35)
    still = await m.get(info["reservation_id"])
    assert still["state"] == "active", "启用后不受 30 秒未启用时限约束"
    await m.release(info["reservation_id"])
    await m.shutdown()


async def test_shutdown_releases_all():
    m = ReservationManager(ttl_s=30)
    ports = [free_port() for _ in range(3)]
    infos = [await m.reserve(p) for p in ports]
    await m.activate(infos[0]["reservation_id"])
    await m.shutdown()
    for p in ports:
        assert can_bind(p, "ipv4") and can_bind(p, "ipv6"), f"端口 {p} 应已释放"
    snap = await m.snapshot()
    assert snap["count"] == 0, snap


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
