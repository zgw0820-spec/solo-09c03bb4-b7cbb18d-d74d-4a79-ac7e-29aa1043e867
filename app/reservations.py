"""容器内 TCP 端口双栈预约。

演练流程（与需求一一对应）：
1. ``reserve(port)``：在**容器内**为 IPv4（0.0.0.0）与 IPv6（::，IPV6_V6ONLY=1）
   同时 bind 但**不 listen**。任一族绑定失败，就关闭本次已占的套接字并抛
   ``PortConflict``（响应里列出已释放的族）。
2. 启用前套接字没有 listen，内核对两族的连接一律回 RST（Connection refused），
   网管可以先把端口填进客户端配置。
3. ``activate(rid)``：在**已占住的原套接字**上 ``listen``（IPv4/IPv6 各一个
   监听器，互不覆盖），可用现有 ``/api/probe`` 对 127.0.0.1 / ::1 核验。
4. ``release(rid)``：关闭监听、关闭套接字、释放端口。
5. 预约创建后 ``ttl_s``（默认 30 秒）内未启用则自动释放。
6. 过期或已关闭的预约号进入终态，**不能**再启用或关闭；即使同一端口已经
   分给新的预约，旧号也不会碰到新预约的套接字（所有操作按预约号查找对象，
   端口索引只做冲突检测，并在释放时校验归属）。

约束：
- 预约保存在进程内，只适用于单进程 uvicorn（compose 默认即单 worker）；
  多 worker / 多副本需要外部协调（见 README 限制）。
- 套接字设置 ``SO_REUSEADDR``：允许演练结束后在 TIME_WAIT 期间复用同一端口；
  对**正在监听**的端口（无论对方是否设置该选项）绑定仍会失败，冲突可检出。
  唯一盲区：对方也是「只 bind 未 listen 且设置 SO_REUSEADDR」的套接字。
"""

from __future__ import annotations

import asyncio
import errno
import secrets
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from typing import Optional

FAMILIES = ("ipv4", "ipv6")
ADDRESSES = {"ipv4": "0.0.0.0", "ipv6": "::"}


# ---------------------------------------------------------------- 异常


class ReservationError(Exception):
    """预约操作的可预期错误，API 层统一翻译成 HTTP 响应。"""

    status_code = 400
    code = "reservation_error"

    def __init__(self, message: str, **fields):
        super().__init__(message)
        self.message = message
        self.fields = fields

    def payload(self) -> dict:
        data = {"code": self.code, "detail": self.message}
        data.update(self.fields)
        return data


class InvalidPort(ReservationError):
    status_code = 400
    code = "invalid_port"


class PortConflict(ReservationError):
    status_code = 409
    code = "port_conflict"

    def __init__(self, port: int, family: str, reason: str, released: Optional[list] = None):
        super().__init__(reason, port=port, family=family, released=released or [])


class ReservationNotFound(ReservationError):
    status_code = 404
    code = "reservation_not_found"

    def __init__(self, reservation_id: str):
        super().__init__(f"预约号 {reservation_id!r} 不存在", reservation_id=reservation_id)


class ReservationGone(ReservationError):
    """预约已过期或已关闭：终态预约号不得再启用/关闭目标。"""

    status_code = 410

    def __init__(self, reservation_id: str, state: str, snapshot: dict):
        self.code = f"reservation_{state}"
        label = "已过期（未在时限内启用）" if state == "expired" else "已关闭"
        super().__init__(
            f"预约号 {reservation_id!r} {label}，不能再次启用或关闭目标",
            reservation=snapshot,
        )


class ActivationFailed(ReservationError):
    status_code = 500
    code = "activation_failed"


# ---------------------------------------------------------------- 预约对象


@dataclass
class PortReservation:
    reservation_id: str
    port: int
    sockets: dict = field(default_factory=dict)  # family -> 已 bind 的 socket
    state: str = "reserved"                      # reserved/active/closed/expired
    created_mono: float = 0.0
    expires_mono: float = 0.0
    created_wall: float = 0.0
    ttl_s: float = 30.0
    activated_at: Optional[str] = None
    closed_at: Optional[str] = None
    close_reason: Optional[str] = None
    servers: list = field(default_factory=list)
    writers: set = field(default_factory=set)
    expiry_task: Optional[asyncio.Task] = field(default=None, repr=False)
    connections: int = 0
    last_peer: Optional[list] = None

    @property
    def expires_at(self) -> str:
        return _iso(self.created_wall + self.ttl_s)

    def info(self, now_mono: float) -> dict:
        if self.state == "reserved":
            family_status = "bound"
            expires_in = max(0.0, round(self.expires_mono - now_mono, 2))
        elif self.state == "active":
            family_status = "listening"
            expires_in = None
        else:
            family_status = "released"
            expires_in = None
        return {
            "reservation_id": self.reservation_id,
            "port": self.port,
            "state": self.state,
            "listening": self.state == "active",
            "families": {
                fam: {"address": ADDRESSES[fam], "status": family_status}
                for fam in FAMILIES
            },
            "ttl_s": self.ttl_s,
            "created_at": _iso(self.created_wall),
            "expires_at": self.expires_at if self.state == "reserved" else None,
            "expires_in_s": expires_in,
            "activated_at": self.activated_at,
            "closed_at": self.closed_at,
            "close_reason": self.close_reason,
            "connections": self.connections,
            "last_peer": self.last_peer,
        }


def _iso(wall_ts: float) -> str:
    return datetime.fromtimestamp(wall_ts, tz=timezone.utc).isoformat(timespec="seconds")


def _os_error(e: OSError) -> str:
    if e.errno is None:
        return str(e)
    try:
        name = errno.errorcode.get(e.errno, "")
    except Exception:  # noqa: BLE001
        name = ""
    text = e.strerror or str(e)
    return f"{name} {e.errno}: {text}".strip()


# ---------------------------------------------------------------- 管理器


class ReservationManager:
    """进程内的端口预约表。所有状态变更都在同一把 asyncio.Lock 下完成。"""

    def __init__(
        self,
        ttl_s: float = 30.0,
        *,
        listen_backlog: int = 128,
        connection_idle_s: float = 5.0,
        max_history: int = 1000,
    ):
        if ttl_s <= 0:
            raise ValueError("ttl_s 必须为正数")
        self.ttl_s = float(ttl_s)
        self.listen_backlog = listen_backlog
        self.connection_idle_s = connection_idle_s
        self.max_history = max_history
        self._lock = asyncio.Lock()
        self._live: dict[str, PortReservation] = {}
        self._by_port: dict[int, str] = {}
        self._history: dict[str, PortReservation] = {}

    # -------------------------------------------------------------- 对外操作

    async def reserve(self, port: int) -> dict:
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise InvalidPort("端口必须是 1–65535 的整数", port=port)
        async with self._lock:
            self._prune_locked()
            other = self._by_port.get(port)
            if other is not None:
                existing = self._live.get(other)
                state = existing.state if existing else "reserved"
                raise PortConflict(
                    port, "both",
                    f"端口 {port} 已被预约 {other!r}（状态 {state}）占用",
                    released=[])

            socket_dict = _bind_dual(port)

            loop = asyncio.get_running_loop()
            now = loop.time()
            res = PortReservation(
                reservation_id=secrets.token_hex(10),
                port=port,
                sockets=socket_dict,
                created_mono=now,
                expires_mono=now + self.ttl_s,
                created_wall=time.time(),
                ttl_s=self.ttl_s,
            )
            self._live[res.reservation_id] = res
            self._by_port[port] = res.reservation_id
            res.expiry_task = asyncio.create_task(
                self._expire_later(res), name=f"reserve-expire-{res.reservation_id}")
            return res.info(now)

    async def activate(self, reservation_id: str) -> dict:
        async with self._lock:
            res = self._live_locked(reservation_id)
            if res.state == "active":  # 重复启用幂等返回，便于重试
                return res.info(asyncio.get_running_loop().time())
            if res.expiry_task is not None:
                res.expiry_task.cancel()
                res.expiry_task = None
            try:
                for fam in FAMILIES:
                    sock = res.sockets.pop(fam)
                    # sock 交给 Server 后由其负责关闭与注销 selector
                    res.servers.append(await asyncio.start_server(
                        partial(self._handle, res),
                        sock=sock,
                        backlog=self.listen_backlog,
                    ))
            except Exception as e:  # noqa: BLE001 - 激活失败要彻底回收
                self._release_locked(res, "closed", f"activation_failed: {e}")
                raise ActivationFailed(
                    f"预约 {reservation_id!r} 启用监听失败，已释放端口 {res.port}: {e}",
                    reservation_id=reservation_id, port=res.port) from e
            res.state = "active"
            res.activated_at = _iso(time.time())
            return res.info(asyncio.get_running_loop().time())

    async def release(self, reservation_id: str) -> dict:
        async with self._lock:
            now = asyncio.get_running_loop().time()
            res = self._live_locked(reservation_id)
            self._release_locked(res, "closed", "closed_by_request")
            return res.info(now)

    async def get(self, reservation_id: str) -> dict:
        async with self._lock:
            now = asyncio.get_running_loop().time()
            return self._live_locked(reservation_id).info(now)

    async def snapshot(self) -> dict:
        async with self._lock:
            now = asyncio.get_running_loop().time()
            return {
                "ttl_s": self.ttl_s,
                "count": len(self._live),
                "reservations": [r.info(now) for r in self._live.values()],
            }

    async def shutdown(self) -> None:
        """进程退出时关闭全部监听与套接字。"""
        async with self._lock:
            for res in list(self._live.values()):
                self._release_locked(res, "closed", "server_shutdown")

    # -------------------------------------------------------------- 内部查询

    def _live_locked(self, reservation_id: str) -> PortReservation:
        """按预约号取预约；终态预约号抛 ReservationGone（不影响任何新预约）。"""
        res = self._live.get(reservation_id)
        if res is not None:
            return res
        terminal = self._history.get(reservation_id)
        if terminal is not None:
            raise ReservationGone(
                reservation_id, terminal.state,
                terminal.info(asyncio.get_running_loop().time()))
        raise ReservationNotFound(reservation_id)

    # -------------------------------------------------------------- 内部变更

    async def _expire_later(self, res: PortReservation) -> None:
        """预约后 ttl_s 内未启用 → 自动释放。任务在启用/关闭时会被取消。"""
        try:
            delay = max(0.0, res.expires_mono - asyncio.get_running_loop().time())
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        async with self._lock:
            if res.state == "reserved":
                self._release_locked(res, "expired", "expired_after_ttl")

    def _release_locked(self, res: PortReservation, state: str, reason: str) -> None:
        """关闭监听/套接字并释放端口；只处理这一个预约对象，绝不按端口查别的预约。"""
        if res.state in ("expired", "closed"):
            return
        task = res.expiry_task
        res.expiry_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

        for srv in res.servers:
            try:
                srv.close()
            except Exception:  # noqa: BLE001
                pass
        res.servers.clear()

        for sock in res.sockets.values():
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
        res.sockets.clear()

        for writer in list(res.writers):
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
        res.writers.clear()

        # 只删属于自己的端口索引；端口若已重新分给新预约，索引指向新预约号，不动它
        if self._by_port.get(res.port) == res.reservation_id:
            del self._by_port[res.port]

        self._live.pop(res.reservation_id, None)
        res.state = state
        res.closed_at = _iso(time.time())
        res.close_reason = reason
        self._history[res.reservation_id] = res
        self._prune_locked()

    def _prune_locked(self) -> None:
        """终态预约号保留一段时间便于区分 410/404；超过上限才丢弃最旧的。"""
        overflow = len(self._history) - self.max_history
        if overflow <= 0:
            return
        oldest = sorted(
            self._history.values(),
            key=lambda r: (r.closed_at or "", r.created_wall),
        )[:overflow]
        for r in oldest:
            self._history.pop(r.reservation_id, None)

    # -------------------------------------------------------------- 监听器

    async def _handle(self, res: PortReservation, reader, writer) -> None:
        """与 target/server.py 行为一致：接受后读一点数据即关闭。"""
        peer = writer.get_extra_info("peername")
        res.connections += 1
        res.last_peer = list(peer) if isinstance(peer, tuple) else peer
        res.writers.add(writer)
        try:
            await asyncio.wait_for(reader.read(64), timeout=self.connection_idle_s)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            pass
        finally:
            res.writers.discard(writer)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------- 绑定时工具


def _bind_dual(port: int) -> dict:
    """IPv6 先、IPv4 后各 bind 一个套接字（不 listen）。

    IPv6 套接字设 IPV6_V6ONLY=1，使两族拥有独立的监听器，激活后同时可连。
    任一族失败：关闭本次已 bind 的套接字后抛 PortConflict。
    """
    acquired: dict[str, socket.socket] = {}

    def fail(family: str, e: OSError) -> None:
        released = []
        for fam, sock in acquired.items():
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
            released.append(fam)
        acquired.clear()
        raise PortConflict(
            port, family,
            f"IPv{family[-1]}（{ADDRESSES[family]}）绑定端口 {port} 失败：{_os_error(e)}；"
            + (f"已释放本次占用的 {released}" if released else "本次未占用其他族"),
            released=released)

    try:
        s6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            s6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            s6.bind((ADDRESSES["ipv6"], port))
            s6.setblocking(False)
        except BaseException:
            s6.close()
            raise
        acquired["ipv6"] = s6
    except OSError as e:
        fail("ipv6", e)

    try:
        s4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s4.bind((ADDRESSES["ipv4"], port))
            s4.setblocking(False)
        except BaseException:
            s4.close()
            raise
        acquired["ipv4"] = s4
    except OSError as e:
        fail("ipv4", e)

    return acquired
